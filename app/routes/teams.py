from datetime import date, datetime, timedelta, timezone
import csv
import io
import re
import zipfile
from xml.sax.saxutils import escape
from urllib.parse import urlparse

from flask import Blueprint, jsonify, request, make_response
from sqlalchemy import func, or_

from app.extensions import db
from app.models.team import Team
from app.models.team_member import TeamMember
from app.models.user import User
from app.models.location import Location
from app.models.zone import Zone
from app.models.operation import Operation
from app.models.operation_log import OperationLog
from app.models.audit_log import AuditLog
from app.models.profile_qualification import ProfileQualification
from app.models.quality_inspection import TeamLeaderAssignment
from app.services.audit_retention import audit_cutoff, purge_expired_audit_logs
from app.models.notification import Notification
from app.services.permissions import get_current_user, roles_required


teams_bp = Blueprint("teams", __name__, url_prefix="/api/teams")
DONE_STATUSES = {"completed", "complete", "approved", "done", "closed"}
CANCELLED_STATUSES = {"cancelled", "canceled"}
ACTIVE_STATUSES = {"assigned", "in progress", "in_progress"}
PENDING_STATUSES = {"created", "pending", "submitted", "rejected"}


def _audit(admin, team, action, details):
    db.session.add(AuditLog(
        actor_id=admin.id,
        organization_id=admin.organization_id,
        action=action,
        resource_type="Team",
        resource_id=str(team.id),
        details=details or {},
    ))


def _notify_admins(admin, team, title, message, notification_type="team"):
    admins = User.query.filter_by(
        organization_id=admin.organization_id,
        role="Admin",
        account_status="active",
    ).all()
    for recipient in admins:
        db.session.add(Notification(
            recipient_id=recipient.id,
            organization_id=admin.organization_id,
            title=title[:160],
            message=message[:1000],
            notification_type=notification_type,
            resource_type="Team",
            resource_id=str(team.id),
        ))


def _team_or_404(team_id, admin):
    return Team.query.filter_by(id=team_id, organization_id=admin.organization_id).first()


def _dt_utc(value):
    if not value:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _team_data(team, admin, include_directory=False):
    member_rows = (
        db.session.query(TeamMember, User)
        .join(User, TeamMember.user_id == User.id)
        .filter(TeamMember.team_id == team.id, User.organization_id == admin.organization_id)
        .order_by(func.lower(User.full_name))
        .all()
    )
    members = [{
        "id": user.id, "name": user.full_name, "email": user.email,
        "role": user.role, "account_status": user.account_status,
        "assigned_at": membership.assigned_at.isoformat() if membership.assigned_at else None,
    } for membership, user in member_rows]

    locations = Location.query.filter_by(
        organization_id=admin.organization_id, team_id=team.id
    ).order_by(Location.name.asc()).all()
    location_ids = [row.id for row in locations]
    zone_filter = [Zone.team_id == team.id]
    if location_ids:
        zone_filter.append(Zone.location_id.in_(location_ids))
    zones = Zone.query.filter(
        Zone.organization_id == admin.organization_id, or_(*zone_filter)
    ).order_by(Zone.name.asc()).all()
    zone_ids = [row.id for row in zones]

    operation_filter = [Operation.team_id == team.id]
    if location_ids:
        operation_filter.append(Operation.location_id.in_(location_ids))
    if zone_ids:
        operation_filter.append(Operation.zone_id.in_(zone_ids))
    operations = Operation.query.filter(
        Operation.organization_id == admin.organization_id,
        or_(*operation_filter),
    ).order_by(Operation.created_at.desc(), Operation.id.desc()).all()

    now = datetime.now(timezone.utc)
    normalized = []
    for operation in operations:
        status = str(operation.status or "").strip().lower()
        completed = status in DONE_STATUSES
        due = _dt_utc(operation.due_at)
        past_due = bool(operation.overdue) or (
            due is not None and due < now and not completed and status not in CANCELLED_STATUSES
        )
        normalized.append((operation, status, completed, past_due))

    total = len(normalized)
    completed_total = sum(1 for _, _, done, _ in normalized if done)
    active_total = sum(1 for _, status, done, _ in normalized if not done and status in ACTIVE_STATUSES)
    pending_total = sum(1 for _, status, done, _ in normalized if not done and status in PENDING_STATUSES)
    overdue_total = sum(1 for _, _, done, past_due in normalized if not done and past_due)
    people_count = len(members)
    supervisors = sum(1 for row in members if str(row["role"]).lower() == "supervisor")
    employees = sum(1 for row in members if str(row["role"]).lower() == "staff")
    completion_rate = round((completed_total / total) * 100, 1) if total else None
    capacity_status = None
    if team.capacity is not None:
        capacity_status = "over_capacity" if people_count > team.capacity else "within_capacity"

    serialized_operations = []
    for operation, status, completed, past_due in normalized:
        serialized_operations.append({
            "id": operation.id, "title": operation.title, "description": operation.description,
            "task_type": operation.task_type, "status": operation.status,
            "team_id": operation.team_id, "location_id": operation.location_id,
            "zone_id": operation.zone_id, "assigned_to_id": operation.assigned_to_id,
            "due_at": operation.due_at.isoformat() if operation.due_at else None,
            "created_at": operation.created_at.isoformat() if operation.created_at else None,
            "updated_at": operation.updated_at.isoformat() if operation.updated_at else None,
            "completed": completed, "overdue_calculated": past_due,
        })

    trend = []
    week_start = (now - timedelta(weeks=7)).replace(hour=0, minute=0, second=0, microsecond=0)
    week_start -= timedelta(days=week_start.weekday())
    for index in range(8):
        start = week_start + timedelta(weeks=index)
        end = start + timedelta(weeks=1)
        created = [
            op for op, _, _, _ in normalized
            if _dt_utc(op.created_at) and start <= _dt_utc(op.created_at) < end
        ]
        completed_in_week = [
            op for op, _, done, _ in normalized
            if done and _dt_utc(op.reviewed_at or op.updated_at or op.created_at)
            and start <= _dt_utc(op.reviewed_at or op.updated_at or op.created_at) < end
        ]
        due_completed = []
        for op in completed_in_week:
            due = _dt_utc(op.due_at)
            if due is not None:
                completed_at = _dt_utc(op.reviewed_at or op.updated_at or op.created_at)
                due_completed.append((due, completed_at))
        on_time = sum(1 for due, completed_at in due_completed if completed_at and completed_at <= due)
        trend.append({
            "week_start": start.date().isoformat(),
            "tasks_created": len(created),
            "tasks_completed": len(completed_in_week),
            "compliance_rate": round(on_time / len(due_completed) * 100, 1) if due_completed else None,
            "due_dated_completions": len(due_completed),
        })

    team_summary = {
        **team.to_dict(), "supervisor_count": supervisors, "employee_count": employees,
        "member_count": people_count, "location_count": len(locations), "zone_count": len(zones),
        "task_count": total, "completed_task_count": completed_total, "active_task_count": active_total,
        "pending_task_count": pending_total, "overdue_task_count": overdue_total,
        "completion_rate": completion_rate, "capacity_status": capacity_status,
    }
    try:
        purge_expired_audit_logs()
    except Exception:
        db.session.rollback()
    audit_rows = AuditLog.query.filter(
        AuditLog.organization_id == admin.organization_id,
        AuditLog.resource_type == "Team",
        AuditLog.resource_id == str(team.id),
        AuditLog.created_at >= audit_cutoff(),
    ).order_by(AuditLog.created_at.desc(), AuditLog.id.desc()).all()
    activity = [{
        **row.to_dict(), "actor_name": row.actor.full_name if row.actor else "System",
        "event_source": "team",
    } for row in audit_rows]
    operation_ids = [item["id"] for item in serialized_operations]
    if operation_ids:
        operation_history = (
            OperationLog.query.filter(OperationLog.operation_id.in_(operation_ids))
            .order_by(OperationLog.created_at.desc(), OperationLog.id.desc())
            .all()
        )
        for row in operation_history:
            activity.append({
                "id": row.id,
                "created_at": row.created_at.isoformat() if row.created_at else None,
                "actor_name": row.actor.full_name if row.actor else "System",
                "action": "task." + str(row.action),
                "resource_type": "Operation",
                "resource_id": str(row.operation_id),
                "event_source": "task",
                "details": {
                    "task_title": row.operation.title if row.operation else "Task",
                    "operation_id": row.operation_id,
                    "previous_status": row.previous_status,
                    "new_status": row.new_status,
                    "message": row.message,
                },
            })
    activity.sort(key=lambda item: item.get("created_at") or "", reverse=True)
    activity = activity

    payload = {
        "team": team_summary, "members": members,
        "locations": [row.to_dict() for row in locations],
        "zones": [row.to_dict() for row in zones],
        "operations": serialized_operations, "activity": activity, "performance": trend,
    }
    if include_directory:
        users = User.query.filter(
            User.organization_id == admin.organization_id, User.account_status == "active",
            User.role.in_(["Supervisor", "Staff"]),
        ).order_by(func.lower(User.full_name)).all()
        assignment_by_user = {}
        assignment_rows = (
            TeamMember.query.join(Team, TeamMember.team_id == Team.id)
            .filter(Team.organization_id == admin.organization_id).all()
        )
        for membership in assignment_rows:
            assignment_by_user.setdefault(membership.user_id, []).append(membership.team_id)
        payload["available_members"] = [{
            "id": user.id, "name": user.full_name, "email": user.email, "role": user.role,
            "assigned_team_ids": assignment_by_user.get(user.id, []),
        } for user in users]
        payload["available_locations"] = [
            row.to_dict() for row in Location.query.filter_by(
                organization_id=admin.organization_id
            ).order_by(Location.name.asc()).all()
        ]
        payload["available_zones"] = [
            row.to_dict() for row in Zone.query.filter_by(
                organization_id=admin.organization_id
            ).order_by(Zone.name.asc()).all()
        ]
    return payload


@teams_bp.route("", methods=["GET", "POST"])
@roles_required("Admin")
def teams_collection():
    admin = get_current_user()
    if request.method == "GET":
        organization_teams = Team.query.filter_by(
            organization_id=admin.organization_id
        ).order_by(Team.name.asc()).all()
        # Keep the summary collection backwards-compatible while exposing
        # real activity, workload and eight-week trend data for the Admin overview.
        insights = [_team_data(team, admin) for team in organization_teams]
        return jsonify({
            "teams": [item["team"] for item in insights],
            "insights": [{
                "team_id": item["team"]["id"],
                "activity": item["activity"][:12],
                "performance": item["performance"],
                "operations": item["operations"],
            } for item in insights],
        }), 200

    data = request.get_json(silent=True) or {}
    name, description, capacity = data.get("name"), data.get("description", ""), data.get("capacity")
    if not isinstance(name, str) or not name.strip():
        return jsonify({"error": "Team name is required."}), 400
    name = name.strip()
    if len(name) > 120:
        return jsonify({"error": "Team name must be 120 characters or fewer."}), 400
    if not isinstance(description, str):
        return jsonify({"error": "Description must be text."}), 400
    if capacity is not None and (isinstance(capacity, bool) or not isinstance(capacity, int) or capacity < 1):
        return jsonify({"error": "Capacity must be a positive whole number or omitted."}), 400
    description = description.strip()
    duplicate = Team.query.filter(
        Team.organization_id == admin.organization_id, func.lower(Team.name) == name.lower()
    ).first()
    if duplicate:
        return jsonify({"error": "A team with this name already exists."}), 409
    team = Team(name=name, description=description or None, organization_id=admin.organization_id, capacity=capacity)
    try:
        db.session.add(team)
        db.session.flush()
        _audit(admin, team, "team.created", {
            "name": name, "description": description,
            "capacity": capacity, "status": "active",
        })
        # Notifications are helpful but must never block team creation.
        # Isolate them in a savepoint so a notification issue rolls back only
        # the notification writes, not the team or its audit record.
        try:
            with db.session.begin_nested():
                _notify_admins(
                    admin, team, "Team created",
                    f'{admin.full_name} created the team "{team.name}".',
                )
        except Exception:
            from flask import current_app
            current_app.logger.exception("Could not create team notifications for team %s", team.id)
        team_payload = team.to_dict()
        db.session.commit()
    except Exception:
        db.session.rollback()
        from flask import current_app
        current_app.logger.exception("Team creation failed for organization %s", admin.organization_id)
        return jsonify({"error": "Team could not be created. Check the team details and try again."}), 500
    return jsonify({"message": "Team created successfully.", "team": team_payload}), 201


@teams_bp.route("/<int:team_id>", methods=["GET", "PATCH"])
@roles_required("Admin")
def team_detail(team_id):
    admin = get_current_user()
    team = _team_or_404(team_id, admin)
    if team is None:
        return jsonify({"error": "Team not found in your organization."}), 404
    if request.method == "GET":
        return jsonify(_team_data(team, admin, include_directory=True)), 200
    if team.status == "archived":
        return jsonify({"error": "Restore this team before editing it."}), 423
    data = request.get_json(silent=True) or {}
    changes = {}
    if "name" in data:
        name = data["name"]
        if not isinstance(name, str) or not name.strip() or len(name.strip()) > 120:
            return jsonify({"error": "Team name must contain 1–120 characters."}), 400
        name = name.strip()
        duplicate = Team.query.filter(
            Team.organization_id == admin.organization_id, Team.id != team.id,
            func.lower(Team.name) == name.lower(),
        ).first()
        if duplicate:
            return jsonify({"error": "A team with this name already exists."}), 409
        if name != team.name:
            changes["name"] = {"before": team.name, "after": name}
            team.name = name
    if "description" in data:
        description = data["description"]
        if not isinstance(description, str):
            return jsonify({"error": "Description must be text."}), 400
        description = description.strip() or None
        if description != team.description:
            changes["description"] = {"before": team.description, "after": description}
            team.description = description
    if "capacity" in data:
        capacity = data["capacity"]
        if capacity is not None and (isinstance(capacity, bool) or not isinstance(capacity, int) or capacity < 1):
            return jsonify({"error": "Capacity must be a positive whole number or null."}), 400
        if capacity != team.capacity:
            changes["capacity"] = {"before": team.capacity, "after": capacity}
            team.capacity = capacity
    if "whatsapp_group_url" in data:
        raw_url = data["whatsapp_group_url"]
        if raw_url is not None and not isinstance(raw_url, str):
            return jsonify({"error": "WhatsApp group invite URL must be text."}), 400
        group_url = (raw_url or "").strip() or None
        if group_url:
            parsed = urlparse(group_url)
            if (
                len(group_url) > 500
                or parsed.scheme != "https"
                or parsed.hostname != "chat.whatsapp.com"
                or not parsed.path.strip("/")
                or parsed.username
                or parsed.password
            ):
                return jsonify({"error": "Use a valid invite URL beginning with https://chat.whatsapp.com/."}), 400
        if group_url != team.whatsapp_group_url:
            changes["whatsapp_group_url"] = {"before": team.whatsapp_group_url, "after": group_url}
            team.whatsapp_group_url = group_url
    if changes:
        _audit(admin, team, "team.updated", changes)
        _notify_admins(admin, team, "Team updated", f'{admin.full_name} updated "{team.name}".')
        try:
            db.session.commit()
        except Exception:
            db.session.rollback()
            return jsonify({"error": "Team could not be updated."}), 500
    return jsonify({"message": "Team updated.", **_team_data(team, admin)}), 200


@teams_bp.post("/<int:team_id>/archive")
@roles_required("Admin")
def archive_team(team_id):
    admin = get_current_user()
    team = _team_or_404(team_id, admin)
    if team is None:
        return jsonify({"error": "Team not found in your organization."}), 404
    if team.status == "archived":
        return jsonify({"message": "Team is already archived.", "team": team.to_dict()}), 200
    team.status = "archived"
    _audit(admin, team, "team.archived", {"name": team.name, "message": "Archived; historical records were retained."})
    _notify_admins(admin, team, "Team archived", f'{admin.full_name} archived "{team.name}". Historical records were retained.')
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        return jsonify({"error": "Team could not be archived."}), 500
    return jsonify({"message": "Team archived. Historical records were retained.", "team": team.to_dict()}), 200


@teams_bp.post("/<int:team_id>/restore")
@roles_required("Admin")
def restore_team(team_id):
    admin = get_current_user()
    team = _team_or_404(team_id, admin)
    if team is None:
        return jsonify({"error": "Team not found in your organization."}), 404
    if team.status == "active":
        return jsonify({"message": "Team is already active.", "team": team.to_dict()}), 200
    team.status = "active"
    _audit(admin, team, "team.restored", {"name": team.name})
    _notify_admins(admin, team, "Team restored", f'{admin.full_name} restored "{team.name}".')
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        return jsonify({"error": "Team could not be restored."}), 500
    return jsonify({"message": "Team restored.", "team": team.to_dict()}), 200


@teams_bp.put("/<int:team_id>/members")
@roles_required("Admin")
def assign_members(team_id):
    admin = get_current_user()
    team = _team_or_404(team_id, admin)
    if team is None:
        return jsonify({"error": "Team not found in your organization."}), 404
    if team.status == "archived":
        return jsonify({"error": "Restore this team before assigning people."}), 423
    data = request.get_json(silent=True) or {}
    member_ids = data.get("member_ids")
    if not isinstance(member_ids, list) or any(isinstance(value, bool) or not isinstance(value, int) for value in member_ids):
        return jsonify({"error": "member_ids must be a list of user IDs."}), 400
    if len(set(member_ids)) != len(member_ids):
        return jsonify({"error": "A user can only appear once in the assignment list."}), 400
    users = User.query.filter(
        User.id.in_(member_ids) if member_ids else User.id == -1,
        User.organization_id == admin.organization_id, User.account_status == "active",
        User.role.in_(["Supervisor", "Staff"]),
    ).all()
    if len(users) != len(member_ids):
        return jsonify({"error": "Every selected person must be an active Supervisor or Staff in your organization."}), 400
    previous = {row.user_id: row for row in TeamMember.query.filter_by(team_id=team.id).all()}
    selected = set(member_ids)
    for user in users:
        if user.role == "Supervisor":
            elsewhere = TeamMember.query.join(Team, TeamMember.team_id == Team.id).filter(
                TeamMember.user_id == user.id, TeamMember.team_id != team.id,
                Team.organization_id == admin.organization_id,
            ).first()
            if elsewhere:
                other_team = db.session.get(Team, elsewhere.team_id)
                return jsonify({"error": f'{user.full_name} is already assigned to "{other_team.name if other_team else "another team"}". Supervisors can only belong to one team.'}), 409
    current_ids = set(previous)
    to_add = [user for user in users if user.id not in current_ids]
    to_remove = [previous[user_id] for user_id in current_ids - selected]
    try:
        for membership in to_remove:
            user = db.session.get(User, membership.user_id)
            db.session.delete(membership)
            _audit(admin, team, "team.member_removed", {
                "member_id": membership.user_id, "member_name": user.full_name if user else "Unknown",
                "role": user.role if user else None,
            })
            _notify_admins(admin, team, "Team member removed", f'{user.full_name if user else "A member"} was removed from team "{team.name}".')
        for user in to_add:
            db.session.add(TeamMember(team_id=team.id, user_id=user.id))
            _audit(admin, team, "team.member_assigned", {
                "member_id": user.id, "member_name": user.full_name, "role": user.role, "team_name": team.name,
            })
            _notify_admins(admin, team, "Team member assigned", f'{user.role} {user.full_name} was added to team "{team.name}".')
        db.session.commit()
    except Exception:
        db.session.rollback()
        return jsonify({"error": "Team membership could not be updated."}), 500
    return jsonify({"message": "Team membership updated.", **_team_data(team, admin, include_directory=True)}), 200


@teams_bp.put("/<int:team_id>/locations")
@roles_required("Admin")
def assign_locations(team_id):
    admin = get_current_user()
    team = _team_or_404(team_id, admin)
    if team is None:
        return jsonify({"error": "Team not found in your organization."}), 404
    if team.status == "archived":
        return jsonify({"error": "Restore this team before assigning locations."}), 423
    data = request.get_json(silent=True) or {}
    ids = data.get("location_ids")
    if not isinstance(ids, list) or any(isinstance(x, bool) or not isinstance(x, int) for x in ids):
        return jsonify({"error": "location_ids must be a list of location IDs."}), 400
    if len(ids) != len(set(ids)):
        return jsonify({"error": "Locations cannot be repeated."}), 400
    locations = Location.query.filter(
        Location.organization_id == admin.organization_id,
        Location.id.in_(ids) if ids else Location.id == -1,
    ).all()
    if len(locations) != len(ids):
        return jsonify({"error": "One or more selected locations are outside your organization or unavailable."}), 400
    currently = Location.query.filter_by(team_id=team.id, organization_id=admin.organization_id).all()
    target = set(ids)
    changes = []
    for row in currently:
        if row.id not in target:
            row.team_id = None
            changes.append({"location_id": row.id, "location_name": row.name, "before_team_id": team.id, "after_team_id": None})
    for row in locations:
        if row.team_id != team.id:
            old_id = row.team_id
            row.team_id = team.id
            changes.append({"location_id": row.id, "location_name": row.name, "before_team_id": old_id, "after_team_id": team.id})
            if old_id:
                old_team = _team_or_404(old_id, admin)
                if old_team:
                    _audit(admin, old_team, "team.location_reassigned", {"location_id": row.id, "location_name": row.name, "before_team_id": old_id, "after_team_id": team.id})
            # A zone explicitly assigned to the previous team follows its
            # location when an Admin moves that location to another team.
            # Zone records and operation history remain intact.
            for zone in Zone.query.filter_by(
                organization_id=admin.organization_id, location_id=row.id
            ).all():
                if zone.team_id and zone.team_id != team.id:
                    previous_zone_team_id = zone.team_id
                    zone.team_id = team.id
                    zone_change = {
                        "zone_id": zone.id, "zone_name": zone.name,
                        "before_team_id": previous_zone_team_id, "after_team_id": team.id,
                        "reason": "parent location reassigned",
                    }
                    changes.append(zone_change)
                    previous_zone_team = _team_or_404(previous_zone_team_id, admin)
                    if previous_zone_team:
                        _audit(admin, previous_zone_team, "team.zone_reassigned", zone_change)
    if changes:
        _audit(admin, team, "team.locations_updated", {"changes": changes})
        _notify_admins(admin, team, "Team locations updated", f'{admin.full_name} updated locations assigned to "{team.name}".')
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        return jsonify({"error": "Team locations could not be updated."}), 500
    return jsonify({"message": "Team locations updated.", **_team_data(team, admin, include_directory=True)}), 200


@teams_bp.put("/<int:team_id>/zones")
@roles_required("Admin")
def assign_zones(team_id):
    admin = get_current_user()
    team = _team_or_404(team_id, admin)
    if team is None:
        return jsonify({"error": "Team not found in your organization."}), 404
    if team.status == "archived":
        return jsonify({"error": "Restore this team before assigning zones."}), 423
    data = request.get_json(silent=True) or {}
    ids = data.get("zone_ids")
    if not isinstance(ids, list) or any(isinstance(x, bool) or not isinstance(x, int) for x in ids):
        return jsonify({"error": "zone_ids must be a list of zone IDs."}), 400
    if len(ids) != len(set(ids)):
        return jsonify({"error": "Zones cannot be repeated."}), 400
    zones = Zone.query.filter(
        Zone.organization_id == admin.organization_id,
        Zone.id.in_(ids) if ids else Zone.id == -1,
    ).all()
    if len(zones) != len(ids):
        return jsonify({"error": "One or more selected zones are outside your organization or unavailable."}), 400
    locations = {row.id: row for row in Location.query.filter_by(organization_id=admin.organization_id).all()}
    current_location_ids = [row.id for row in locations.values() if row.team_id == team.id]
    existing_scope_filter = [Zone.team_id == team.id]
    if current_location_ids:
        existing_scope_filter.append(Zone.location_id.in_(current_location_ids))
    existing_scope_ids = {
        row.id for row in Zone.query.filter(
            Zone.organization_id == admin.organization_id,
            or_(*existing_scope_filter),
        ).all()
    }
    unavailable_zones = [
        row.name for row in zones
        if row.status != "active" and row.id not in existing_scope_ids
    ]
    if unavailable_zones:
        return jsonify({
            "error": "Only active zones can be newly assigned to teams. Restore or activate these zones first: " + ", ".join(unavailable_zones[:10])
        }), 409
    for zone in zones:
        loc = locations.get(zone.location_id)
        if loc and loc.team_id not in (None, team.id):
            return jsonify({"error": f'Zone "{zone.name}" belongs to a location assigned to another team. Reassign that location first.'}), 409
    currently = Zone.query.filter_by(team_id=team.id, organization_id=admin.organization_id).all()
    target = set(ids)
    changes = []
    for row in currently:
        if row.id not in target:
            row.team_id = None
            changes.append({"zone_id": row.id, "zone_name": row.name, "before_team_id": team.id, "after_team_id": None})
    for row in zones:
        if row.team_id != team.id:
            old_id = row.team_id
            row.team_id = team.id
            changes.append({"zone_id": row.id, "zone_name": row.name, "before_team_id": old_id, "after_team_id": team.id})
            if old_id:
                old_team = _team_or_404(old_id, admin)
                if old_team:
                    _audit(admin, old_team, "team.zone_reassigned", {"zone_id": row.id, "zone_name": row.name, "before_team_id": old_id, "after_team_id": team.id})
    if changes:
        _audit(admin, team, "team.zones_updated", {"changes": changes})
        _notify_admins(admin, team, "Team zones updated", f'{admin.full_name} updated zones assigned to "{team.name}".')
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        return jsonify({"error": "Team zones could not be updated."}), 500
    return jsonify({"message": "Team zones updated.", **_team_data(team, admin, include_directory=True)}), 200



# Supervisor Teams page: own-team overview plus a strictly limited organisation search.
@teams_bp.get("/supervisor/mine")
@roles_required("Supervisor")
def supervisor_own_team():
    """Return only the signed-in supervisor's own team workspace data.

    Keep this endpoint independent from the larger admin team serializer:
    the supervisor workspace should not fail because an unrelated admin
    directory, audit-retention, or optional relationship serializer fails.
    """
    user = get_current_user()
    memberships = (
        TeamMember.query.join(Team, TeamMember.team_id == Team.id)
        .filter(
            TeamMember.user_id == user.id,
            Team.organization_id == user.organization_id,
            Team.status == "active",
        )
        .all()
    )
    team_ids = {row.team_id for row in memberships}
    if len(team_ids) != 1:
        return jsonify({"error": "Your account must belong to exactly one active team."}), 409

    team = Team.query.filter_by(
        id=next(iter(team_ids)), organization_id=user.organization_id, status="active"
    ).first()
    if team is None:
        return jsonify({"error": "Your assigned team is unavailable."}), 404

    locations = Location.query.filter_by(
        organization_id=user.organization_id, team_id=team.id
    ).order_by(Location.name.asc()).all()
    location_ids = [row.id for row in locations]

    zone_rules = [Zone.team_id == team.id]
    if location_ids:
        zone_rules.append(Zone.location_id.in_(location_ids))
    zones = Zone.query.filter(
        Zone.organization_id == user.organization_id, or_(*zone_rules)
    ).order_by(Zone.name.asc()).all()
    zone_ids = [row.id for row in zones]

    operation_rules = [Operation.team_id == team.id]
    if location_ids:
        operation_rules.append(Operation.location_id.in_(location_ids))
    if zone_ids:
        operation_rules.append(Operation.zone_id.in_(zone_ids))
    operations = Operation.query.filter(
        Operation.organization_id == user.organization_id,
        or_(*operation_rules),
    ).order_by(Operation.created_at.desc(), Operation.id.desc()).all()

    member_rows = (
        db.session.query(TeamMember, User)
        .join(User, TeamMember.user_id == User.id)
        .filter(
            TeamMember.team_id == team.id,
            User.organization_id == user.organization_id,
        )
        .order_by(func.lower(User.full_name))
        .all()
    )
    qualification_rows = ProfileQualification.query.filter(
        ProfileQualification.user_id.in_([member.id for _, member in member_rows])
    ).order_by(ProfileQualification.title.asc()).all() if member_rows else []
    qualifications_by_user = {}
    for qualification in qualification_rows:
        qualifications_by_user.setdefault(qualification.user_id, []).append({
            "title": qualification.title, "issuer": qualification.issuer,
        })
    team_leader_assignment = TeamLeaderAssignment.query.filter_by(
        team_id=team.id, organization_id=user.organization_id
    ).first()
    members = [{
        "id": member.id,
        "name": member.full_name,
        "role": member.role,
        "account_status": member.account_status,
        "personnel_avatar_url": member.personnel_avatar_url,
        "skills": member.skills or [],
        "qualifications": qualifications_by_user.get(member.id, []),
        "is_team_leader": bool(team_leader_assignment and team_leader_assignment.user_id == member.id),
        "assigned_at": membership.assigned_at.isoformat() if membership.assigned_at else None,
    } for membership, member in member_rows]

    now = datetime.now(timezone.utc)
    normalized = []
    for op in operations:
        status = str(op.status or "").strip().lower()
        completed = status in DONE_STATUSES
        due = _dt_utc(op.due_at)
        overdue = bool(op.overdue) or (
            due is not None and due < now and not completed and status not in CANCELLED_STATUSES
        )
        normalized.append((op, status, completed, overdue))

    total = len(normalized)
    completed_count = sum(1 for _, _, done, _ in normalized if done)
    active_count = sum(1 for _, status, done, _ in normalized if not done and status in ACTIVE_STATUSES)
    pending_count = sum(1 for _, status, done, _ in normalized if not done and status in PENDING_STATUSES)
    overdue_count = sum(1 for _, _, done, overdue in normalized if not done and overdue)
    supervisor_count = sum(1 for row in members if str(row["role"]).lower() == "supervisor")
    staff_count = sum(1 for row in members if str(row["role"]).lower() == "staff")

    serialized_operations = [{
        "id": op.id, "title": op.title, "description": op.description,
        "status": op.status, "team_id": op.team_id,
        "location_id": op.location_id, "zone_id": op.zone_id,
        "assigned_to_id": op.assigned_to_id, "priority": op.priority,
        "task_type": op.task_type,
        "due_at": op.due_at.isoformat() if op.due_at else None,
        "created_at": op.created_at.isoformat() if op.created_at else None,
        "completed": done, "overdue_calculated": overdue,
    } for op, _status, done, overdue in normalized]

    # A missing/expired audit table must not take down the team overview.
    activity = []
    try:
        audit_rows = AuditLog.query.filter(
            AuditLog.organization_id == user.organization_id,
            AuditLog.resource_type == "Team",
            AuditLog.resource_id == str(team.id),
            AuditLog.created_at >= audit_cutoff(),
        ).order_by(AuditLog.created_at.desc(), AuditLog.id.desc()).limit(100).all()
        activity.extend({
            "id": row.id,
            "created_at": row.created_at.isoformat() if row.created_at else None,
            "actor_name": row.actor.full_name if row.actor else "System",
            "action": row.action or "Team activity",
            "resource_type": row.resource_type,
            "resource_id": row.resource_id,
            "event_source": "team",
            "details": row.details or {},
        } for row in audit_rows)

        operation_ids = [op.id for op in operations]
        if operation_ids:
            history = OperationLog.query.filter(
                OperationLog.operation_id.in_(operation_ids)
            ).order_by(OperationLog.created_at.desc(), OperationLog.id.desc()).limit(200).all()
            activity.extend({
                "id": row.id,
                "created_at": row.created_at.isoformat() if row.created_at else None,
                "actor_name": row.actor.full_name if row.actor else "System",
                "action": "operation." + str(row.action),
                "resource_type": "Operation",
                "resource_id": str(row.operation_id),
                "event_source": "operation",
                "details": {
                    "task_title": row.operation.title if row.operation else "Operation",
                    "operation_id": row.operation_id,
                    "previous_status": row.previous_status,
                    "new_status": row.new_status,
                    "message": row.message,
                },
            } for row in history)
        activity.sort(key=lambda item: item.get("created_at") or "", reverse=True)
    except Exception:
        db.session.rollback()
        activity = []

    # Build the eight-week overview trend from this team's own operations.
    week_start = (now - timedelta(weeks=7)).replace(hour=0, minute=0, second=0, microsecond=0)
    week_start -= timedelta(days=week_start.weekday())
    trend = []
    for index in range(8):
        start_at = week_start + timedelta(weeks=index)
        end_at = start_at + timedelta(weeks=1)
        created = [op for op in operations if op.created_at and start_at <= _dt_utc(op.created_at) < end_at]
        completed_rows = [
            op for op, _status, done, _overdue in normalized
            if done and _dt_utc(op.reviewed_at or op.updated_at or op.created_at)
            and start_at <= _dt_utc(op.reviewed_at or op.updated_at or op.created_at) < end_at
        ]
        due_rows = [op for op in completed_rows if op.due_at]
        on_time = sum(
            1 for op in due_rows
            if _dt_utc(op.reviewed_at or op.updated_at or op.created_at) <= _dt_utc(op.due_at)
        )
        trend.append({
            "week_start": start_at.date().isoformat(),
            "tasks_created": len(created),
            "tasks_completed": len(completed_rows),
            "compliance_rate": round(on_time / len(due_rows) * 100, 1) if due_rows else None,
            "due_dated_completions": len(due_rows),
        })

    return jsonify({
        "team": {
            "id": team.id, "name": team.name, "description": team.description,
            "status": team.status, "capacity": team.capacity,
            "capacity_status": "over_capacity" if team.capacity is not None and len(members) > team.capacity
                else "within_capacity" if team.capacity is not None else None,
            "member_count": len(members), "supervisor_count": supervisor_count,
            "staff_count": staff_count, "location_count": len(locations),
            "zone_count": len(zones), "total_operation_count": total,
            "completed_operation_count": completed_count,
            "active_operation_count": active_count,
            "pending_operation_count": pending_count,
            "overdue_operation_count": overdue_count,
            "completion_rate": round(completed_count / total * 100, 1) if total else None,
        },
        "operations": serialized_operations,
        "members": members,
        "locations": [{"id": row.id, "name": row.name, "status": row.status} for row in locations],
        "zones": [{"id": row.id, "name": row.name, "location_id": row.location_id, "status": row.status} for row in zones],
        "performance": trend,
        "activity": activity,
    }), 200


@teams_bp.patch("/supervisor/mine")
@roles_required("Supervisor")
def supervisor_update_own_team():
    user = get_current_user()
    memberships = TeamMember.query.join(Team, TeamMember.team_id == Team.id).filter(
        TeamMember.user_id == user.id, Team.organization_id == user.organization_id,
        Team.status == "active",
    ).all()
    team_ids = {row.team_id for row in memberships}
    if len(team_ids) != 1:
        return jsonify({"error": "Your account must belong to exactly one active team."}), 409
    team = Team.query.filter_by(id=next(iter(team_ids)), organization_id=user.organization_id, status="active").first()
    if team is None:
        return jsonify({"error": "Your assigned team is unavailable."}), 404
    data = request.get_json(silent=True) or {}
    changes = {}
    if "description" in data:
        value = data.get("description")
        if not isinstance(value, str) or len(value.strip()) > 2000:
            return jsonify({"error": "Team description must be 2,000 characters or fewer."}), 400
        value = value.strip() or None
        if team.description != value:
            changes["description"] = {"before": team.description, "after": value}
            team.description = value
    if "capacity" in data:
        value = data.get("capacity")
        if value in ("", None):
            value = None
        elif isinstance(value, bool) or not isinstance(value, int) or value < 1:
            return jsonify({"error": "Capacity must be a positive whole number or blank."}), 400
        if team.capacity != value:
            changes["capacity"] = {"before": team.capacity, "after": value}
            team.capacity = value
    if not changes:
        return jsonify({"message": "No team details changed.", "team": team.to_dict()}), 200
    _audit(user, team, "team.details_updated", changes)
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        return jsonify({"error": "Team details could not be saved."}), 500
    return jsonify({"message": "Team details updated.", "team": team.to_dict()}), 200


@teams_bp.get("/supervisor/performance")
@roles_required("Supervisor")
def supervisor_team_performance():
    user = get_current_user()
    memberships = TeamMember.query.join(Team, TeamMember.team_id == Team.id).filter(
        TeamMember.user_id == user.id, Team.organization_id == user.organization_id,
        Team.status == "active",
    ).all()
    team_ids = {row.team_id for row in memberships}
    if len(team_ids) != 1:
        return jsonify({"error": "Your account must belong to exactly one active team."}), 409
    team = Team.query.filter_by(id=next(iter(team_ids)), organization_id=user.organization_id, status="active").first()
    if team is None:
        return jsonify({"error": "Your assigned team is unavailable."}), 404

    today = datetime.now(timezone.utc).date()
    try:
        end_day = date.fromisoformat((request.args.get("end_date") or today.isoformat()).strip())
        start_day = date.fromisoformat((request.args.get("start_date") or (today - timedelta(days=29)).isoformat()).strip())
    except ValueError:
        return jsonify({"error": "Dates must use YYYY-MM-DD format."}), 400
    if start_day > end_day or (end_day - start_day).days > 3660:
        return jsonify({"error": "Choose a valid date range of up to 10 years."}), 400
    start_at = datetime.combine(start_day, datetime.min.time(), tzinfo=timezone.utc)
    end_at = datetime.combine(end_day + timedelta(days=1), datetime.min.time(), tzinfo=timezone.utc)

    locations = Location.query.filter_by(organization_id=user.organization_id, team_id=team.id).all()
    location_ids = [x.id for x in locations]
    zone_rules = [Zone.team_id == team.id]
    if location_ids:
        zone_rules.append(Zone.location_id.in_(location_ids))
    zones = Zone.query.filter(Zone.organization_id == user.organization_id, or_(*zone_rules)).all()
    zone_ids = [x.id for x in zones]
    operation_rules = [Operation.team_id == team.id]
    if location_ids:
        operation_rules.append(Operation.location_id.in_(location_ids))
    if zone_ids:
        operation_rules.append(Operation.zone_id.in_(zone_ids))
    operations = Operation.query.filter(
        Operation.organization_id == user.organization_id,
        Operation.created_at >= start_at, Operation.created_at < end_at,
        or_(*operation_rules),
    ).order_by(Operation.created_at.asc(), Operation.id.asc()).all()

    operation_type = (request.args.get("operation_type") or "").strip()
    priority = (request.args.get("priority") or "").strip().lower()
    location_filter = (request.args.get("location_id") or "").strip()
    zone_filter = (request.args.get("zone_id") or "").strip()
    if operation_type:
        operations = [op for op in operations if (op.task_type or "").lower() == operation_type.lower()]
    if priority:
        operations = [op for op in operations if (op.priority or "").lower() == priority]
    if location_filter:
        try:
            wanted = int(location_filter)
        except ValueError:
            return jsonify({"error": "location_id must be an integer."}), 400
        if wanted not in location_ids:
            return jsonify({"error": "Location filter is outside your team."}), 403
        operations = [op for op in operations if op.location_id == wanted]
    if zone_filter:
        try:
            wanted = int(zone_filter)
        except ValueError:
            return jsonify({"error": "zone_id must be an integer."}), 400
        if wanted not in zone_ids:
            return jsonify({"error": "Zone filter is outside your team."}), 403
        operations = [op for op in operations if op.zone_id == wanted]

    # Rank every active person assigned to this team, including its supervisor.
    team_member_rows = db.session.query(TeamMember, User).join(
        User, TeamMember.user_id == User.id
    ).filter(
        TeamMember.team_id == team.id, User.organization_id == user.organization_id,
        User.role.in_(["Supervisor", "Staff"]), User.account_status == "active",
    ).order_by(func.lower(User.full_name)).all()
    team_members = [(membership, member) for membership, member in team_member_rows]
    all_org_staff = User.query.filter_by(organization_id=user.organization_id, role="Staff", account_status="active").all()
    memberships_all = TeamMember.query.join(Team, Team.id == TeamMember.team_id).filter(
        Team.organization_id == user.organization_id, Team.status == "active",
    ).all()
    org_team_by_user = {}
    for membership in memberships_all:
        org_team_by_user.setdefault(membership.user_id, set()).add(membership.team_id)

    def stats_for(member_id, rows):
        assigned = [op for op in rows if op.assigned_to_id == member_id]
        if not assigned:
            return {"assigned": 0, "completed": 0, "completion_rate": None, "on_time_rate": None,
                    "overdue_rate": None, "score": None, "weighted_effort": 0, "trend": []}
        total_weight = completed_weight = due_weight = on_time_weight = overdue_weight = 0.0
        completed_count = overdue_count = 0
        weekly = {}
        now = datetime.now(timezone.utc)
        for op in assigned:
            priority_weight = {"low": 0.8, "normal": 1.0, "high": 1.2, "urgent": 1.5}.get((op.priority or "normal").lower(), 1.0)
            weight = max(1, int(op.estimated_minutes or 60)) * priority_weight
            total_weight += weight
            done = str(op.status or "").lower() in DONE_STATUSES
            due = _dt_utc(op.due_at)
            completed_at = _dt_utc(op.reviewed_at or op.submitted_at or op.updated_at or op.created_at) if done else None
            overdue = not done and str(op.status or "").lower() not in CANCELLED_STATUSES and (
                bool(op.overdue) or (due is not None and due < now)
            )
            if done:
                completed_count += 1
                completed_weight += weight
                if due is not None:
                    due_weight += weight
                    if completed_at and completed_at <= due:
                        on_time_weight += weight
            if overdue:
                overdue_count += 1
                overdue_weight += weight
            if op.created_at:
                iso = _dt_utc(op.created_at).isocalendar()
                label = str(iso.year) + "-W" + str(iso.week).zfill(2)
                bucket = weekly.setdefault(label, {"assigned": 0, "completed": 0})
                bucket["assigned"] += 1
                bucket["completed"] += int(done)
        completion = completed_weight / total_weight * 100 if total_weight else None
        punctuality = on_time_weight / due_weight * 100 if due_weight else None
        overdue_rate = overdue_weight / total_weight * 100 if total_weight else None
        score = None
        if len(assigned) >= 3:
            parts = [(completion, 0.5), (punctuality, 0.3), (100 - overdue_rate, 0.2)]
            valid = [(value, weight) for value, weight in parts if value is not None]
            score = round(sum(value * weight for value, weight in valid) / sum(weight for _, weight in valid), 1) if valid else None
        return {
            "assigned": len(assigned), "completed": completed_count,
            "completion_rate": round(completion, 1) if completion is not None else None,
            "on_time_rate": round(punctuality, 1) if punctuality is not None else None,
            "overdue_rate": round(overdue_rate, 1) if overdue_rate is not None else None,
            "score": score, "weighted_effort": round(total_weight, 1),
            "trend": [{"period": key, **value} for key, value in sorted(weekly.items())],
        }

    team_stats = [
        (membership, member, stats_for(member.id, operations))
        for membership, member in team_members
    ]
    # Team ranking is scoped to every active member of this team. No identities
    # or scores from other teams are exposed by this endpoint.
    ranked = sorted(
        [(member, stats) for _membership, member, stats in team_stats if stats["score"] is not None],
        key=lambda pair: (-pair[1]["score"], pair[0].full_name.casefold(), pair[0].id),
    )
    team_rank = {member.id: index + 1 for index, (member, _stats) in enumerate(ranked)}
    result_members = []
    for membership, member, stats in team_stats:
        result_members.append({
            "id": member.id, "name": member.full_name, "role": member.role,
            "assigned_at": membership.assigned_at.isoformat() if membership.assigned_at else None,
            "score": stats["score"],
            "team_rank": team_rank.get(member.id), "team_ranked_count": len(ranked),
            "assigned": stats["assigned"], "completed": stats["completed"],
            "completion_rate": stats["completion_rate"], "on_time_rate": stats["on_time_rate"],
            "overdue_rate": stats["overdue_rate"], "weighted_effort": stats["weighted_effort"],
            "trend": stats["trend"], "insufficient_data": stats["score"] is None,
        })
    # Team-level metrics cover every authorised operation in this team scope,
    # including operations not currently assigned to an individual staff member.
    now = datetime.now(timezone.utc)
    done_rows = [op for op in operations if str(op.status or "").lower() in DONE_STATUSES]
    cancelled_rows = [op for op in operations if str(op.status or "").lower() in CANCELLED_STATUSES]
    pending_rows = [op for op in operations if op not in done_rows and op not in cancelled_rows]
    overdue_rows = []
    total_weight = completed_weight = due_completed_weight = on_time_weight = overdue_weight = 0.0
    for op in operations:
        priority_weight = {"low": 0.8, "normal": 1.0, "high": 1.2, "urgent": 1.5}.get((op.priority or "normal").lower(), 1.0)
        weight = max(1, int(op.estimated_minutes or 60)) * priority_weight
        total_weight += weight
        done = op in done_rows
        due = _dt_utc(op.due_at)
        completed_at = _dt_utc(op.reviewed_at or op.submitted_at or op.updated_at or op.created_at) if done else None
        if done:
            completed_weight += weight
            if due is not None:
                due_completed_weight += weight
                if completed_at and completed_at <= due:
                    on_time_weight += weight
        elif op not in cancelled_rows and (bool(op.overdue) or (due is not None and due < now)):
            overdue_rows.append(op)
            overdue_weight += weight
    completion_rate = completed_weight / total_weight * 100 if total_weight else None
    on_time_rate = on_time_weight / due_completed_weight * 100 if due_completed_weight else None
    overdue_rate = overdue_weight / total_weight * 100 if total_weight else None
    score_parts = [(completion_rate, 0.5), (on_time_rate, 0.3), (100 - overdue_rate if overdue_rate is not None else None, 0.2)]
    valid_parts = [(value, weight) for value, weight in score_parts if value is not None]
    team_score = round(sum(value * weight for value, weight in valid_parts) / sum(weight for _, weight in valid_parts), 1) if len(operations) >= 3 and valid_parts else None
    # Delivery trend is event-based, not a count of current statuses grouped
    # under each operation's creation week. Count creation and completion in
    # the actual week each event occurred, bounded by the selected date range.
    trend_operations = Operation.query.filter(
        Operation.organization_id == user.organization_id,
        or_(*operation_rules),
        or_(
            and_(Operation.created_at >= start_at, Operation.created_at < end_at),
            and_(
                Operation.status.in_(list(DONE_STATUSES)),
                func.coalesce(Operation.reviewed_at, Operation.submitted_at, Operation.updated_at, Operation.created_at) >= start_at,
                func.coalesce(Operation.reviewed_at, Operation.submitted_at, Operation.updated_at, Operation.created_at) < end_at,
            ),
        ),
    ).order_by(Operation.created_at.asc(), Operation.id.asc()).all()
    weekly_team = {}
    def add_week_event(event_at, event_kind):
        if not event_at:
            return
        event_time = _dt_utc(event_at)
        if event_time is None or not (start_at <= event_time < end_at):
            return
        week_date = event_time.date()
        week_start = week_date - timedelta(days=week_date.weekday())
        key = week_start.isoformat()
        bucket = weekly_team.setdefault(key, {"week_start": key, "created": 0, "completed": 0})
        bucket[event_kind] += 1
    for op in trend_operations:
        add_week_event(op.created_at, "created")
        if str(op.status or "").lower() in DONE_STATUSES:
            add_week_event(op.reviewed_at or op.submitted_at or op.updated_at or op.created_at, "completed")
    team_overview = {
        "total_operations": len(operations), "completed": len(done_rows), "pending": len(pending_rows),
        "overdue": len(overdue_rows), "cancelled": len(cancelled_rows),
        "completion_rate": round(completion_rate, 1) if completion_rate is not None else None,
        "on_time_rate": round(on_time_rate, 1) if on_time_rate is not None else None,
        "overdue_rate": round(overdue_rate, 1) if overdue_rate is not None else None,
        "score": team_score, "weighted_effort": round(total_weight, 1),
    }
    return jsonify({
        "period": {"start_date": start_day.isoformat(), "end_date": end_day.isoformat()},
        "team": {"id": team.id, "name": team.name}, "team_overview": team_overview,
        "weekly_trend": [weekly_team[key] for key in sorted(weekly_team)],
        "current_member": None,
        "members": result_members,
        "operation_types": sorted({op.task_type for op in operations if op.task_type}),
        "priorities": ["Low", "Normal", "High", "Urgent"],
        "locations": [{"id": x.id, "name": x.name} for x in locations],
        "zones": [{"id": x.id, "name": x.name} for x in zones],
        "methodology": "Team leaderboard includes all active Staff and Supervisor members. Operation metrics use the selected reporting period; team tenure uses the member's assigned_at date. Difficulty-weighted score: completion 50%, punctuality 30%, overdue avoidance 20%. Each operation is weighted by estimated minutes and priority. A performance score requires at least three assigned operations.",
    }), 200


@teams_bp.get("/supervisor/search")
@roles_required("Supervisor")
def supervisor_search_teams():
    user = get_current_user()
    query = (request.args.get("q") or "").strip()
    if len(query) < 1:
        return jsonify({"teams": []}), 200
    if len(query) > 80:
        return jsonify({"error": "Search query is too long."}), 400
    own_ids = {
        row.team_id for row in TeamMember.query.join(Team, TeamMember.team_id == Team.id)
        .filter(TeamMember.user_id == user.id, Team.organization_id == user.organization_id)
        .all()
    }
    matches = Team.query.filter(
        Team.organization_id == user.organization_id,
        Team.status == "active",
        Team.id.notin_(own_ids) if own_ids else Team.id > 0,
        func.lower(Team.name).like("%" + query.lower().replace("%", r"\%").replace("_", r"\_") + "%"),
    ).order_by(Team.name.asc()).limit(8).all()
    return jsonify({"teams": [{
        "id": team.id, "name": team.name, "description": team.description
    } for team in matches]}), 200



@teams_bp.get("/supervisor/navigation-search")
@roles_required("Supervisor")
def supervisor_navigation_search():
    user = get_current_user()
    query = (request.args.get("q") or "").strip()
    if len(query) < 1:
        return jsonify({"teams": [], "members": []}), 200
    if len(query) > 80:
        return jsonify({"error": "Search query is too long."}), 400
    pattern = "%" + query.lower().replace("%", r"\\%").replace("_", r"\\_") + "%"
    own_team_ids = {
        row.team_id for row in TeamMember.query.join(Team, TeamMember.team_id == Team.id)
        .filter(TeamMember.user_id == user.id, Team.organization_id == user.organization_id)
        .all()
    }
    team_scope = Team.id.notin_(own_team_ids) if own_team_ids else Team.id > 0
    team_rows = Team.query.filter(
        Team.organization_id == user.organization_id,
        Team.status == "active",
        team_scope,
        func.lower(Team.name).like(pattern),
    ).order_by(Team.name.asc()).limit(8).all()
    member_rows = (
        db.session.query(User, Team)
        .join(TeamMember, TeamMember.user_id == User.id)
        .join(Team, Team.id == TeamMember.team_id)
        .filter(
            User.organization_id == user.organization_id,
            Team.organization_id == user.organization_id,
            Team.status == "active",
            func.lower(User.full_name).like(pattern),
        )
        .order_by(User.full_name.asc(), Team.name.asc())
        .limit(30).all()
    )
    members = [{
        "id": member.id,
        "name": member.full_name,
        "role": member.role,
        "team_id": team.id,
        "team_name": team.name,
    } for member, team in member_rows]
    return jsonify({
        "teams": [{"id": team.id, "name": team.name, "description": team.description} for team in team_rows],
        "members": members,
    }), 200


@teams_bp.get("/supervisor/<int:team_id>")
@roles_required("Supervisor")
def supervisor_view_other_team(team_id):
    user = get_current_user()
    own_ids = {
        row.team_id for row in TeamMember.query.join(Team, TeamMember.team_id == Team.id)
        .filter(TeamMember.user_id == user.id, Team.organization_id == user.organization_id)
        .all()
    }
    if team_id in own_ids:
        return jsonify({"error": "Use your own-team overview for this team."}), 400
    team = Team.query.filter_by(
        id=team_id, organization_id=user.organization_id, status="active"
    ).first()
    if team is None:
        return jsonify({"error": "Team not found in your organization."}), 404
    data = _team_data(team, user)
    summary = data["team"]
    # Deliberately return no member identities/counts, operations, locations,
    # zones, contact details, or administrative controls for another team.
    return jsonify({"team": {
        "id": summary["id"], "name": summary["name"],
        "description": summary.get("description"), "status": summary.get("status"),
        "team_performance_score": summary.get("completion_rate"),
    }}), 200

def _export_rows(payload):
    team = payload["team"]
    rows = [["Section", "Field", "Value"]]
    summary_fields = (
        "id", "name", "description", "status", "capacity", "member_count", "supervisor_count",
        "employee_count", "location_count", "zone_count", "task_count", "completed_task_count",
        "active_task_count", "pending_task_count", "overdue_task_count", "completion_rate",
        "capacity_status", "created_at",
    )
    for field in summary_fields:
        rows.append(["Team summary", field.replace("_", " ").title(), team.get(field)])
    sections = (
        ("People", payload["members"], ("name", "email", "role", "account_status", "assigned_at")),
        ("Locations", payload["locations"], ("name", "address", "status", "created_at")),
        ("Zones", payload["zones"], ("name", "location_id", "team_id", "status", "created_at")),
        ("Tasks", payload["operations"], ("id", "title", "task_type", "status", "assigned_to_id", "location_id", "zone_id", "due_at", "created_at", "updated_at", "overdue_calculated")),
        ("Performance", payload["performance"], ("week_start", "tasks_created", "tasks_completed", "compliance_rate", "due_dated_completions")),
        ("Activity history", payload["activity"], ("created_at", "actor_name", "action", "details")),
    )
    for section, entries, keys in sections:
        rows.append([section, "", ""])
        for entry in entries:
            rows.append([section, " | ".join(str(entry.get(key) or "") for key in keys), ""])
    return [["" if value is None else str(value) for value in row] for row in rows]


def _xlsx_bytes(rows):
    def col_name(number):
        name = ""
        while number:
            number, remainder = divmod(number - 1, 26)
            name = chr(65 + remainder) + name
        return name
    sheet_rows = []
    for row_index, row in enumerate(rows, 1):
        cells = []
        for column_index, value in enumerate(row, 1):
            cells.append(f'<c r="{col_name(column_index)}{row_index}" t="inlineStr"><is><t xml:space="preserve">{escape(str(value))}</t></is></c>')
        sheet_rows.append(f'<row r="{row_index}">{"".join(cells)}</row>')
    sheet_xml = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>' + '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>' + "".join(sheet_rows) + '</sheetData></worksheet>'
    content_types = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>' + '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/><Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/></Types>'
    root_rels = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>' + '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/></Relationships>'
    workbook = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>' + '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="Team report" sheetId="1" r:id="rId1"/></sheets></workbook>'
    workbook_rels = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>' + '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/></Relationships>'
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as workbook_zip:
        workbook_zip.writestr("[Content_Types].xml", content_types)
        workbook_zip.writestr("_rels/.rels", root_rels)
        workbook_zip.writestr("xl/workbook.xml", workbook)
        workbook_zip.writestr("xl/_rels/workbook.xml.rels", workbook_rels)
        workbook_zip.writestr("xl/worksheets/sheet1.xml", sheet_xml)
    return output.getvalue()


def _pdf_bytes(lines):
    pages = [lines[index:index + 48] for index in range(0, max(len(lines), 1), 48)]
    objects = {
        1: b"<< /Type /Catalog /Pages 2 0 R >>",
        3: b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    }
    page_ids = [4 + index * 2 for index in range(len(pages))]
    objects[2] = ("<< /Type /Pages /Kids [" + " ".join(f"{page_id} 0 R" for page_id in page_ids) + f"] /Count {len(pages)} >>").encode("ascii")
    for index, page_lines in enumerate(pages):
        page_id, content_id = 4 + index * 2, 5 + index * 2
        commands = ["BT", "/F1 10 Tf", "50 760 Td", "14 TL"]
        for line in page_lines:
            safe = str(line).encode("latin-1", "replace").decode("latin-1")
            safe = safe.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
            commands.extend([f"({safe[:170]}) Tj", "T*"])
        commands.append("ET")
        stream = "\n".join(commands).encode("latin-1")
        objects[page_id] = f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 3 0 R >> >> /Contents {content_id} 0 R >>".encode("ascii")
        objects[content_id] = f"<< /Length {len(stream)} >>\nstream\n".encode("ascii") + stream + b"\nendstream"
    output = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = [0]
    for object_id in range(1, max(objects) + 1):
        offsets.append(len(output))
        output.extend(f"{object_id} 0 obj\n".encode("ascii"))
        output.extend(objects[object_id] + b"\nendobj\n")
    xref_offset = len(output)
    output.extend(f"xref\n0 {len(offsets)}\n".encode("ascii"))
    output.extend(b"0000000000 65535 f \n")
    for offset in offsets[1:]:
        output.extend(f"{offset:010d} 00000 n \n".encode("ascii"))
    output.extend(f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref_offset}\n%%EOF".encode("ascii"))
    return bytes(output)


@teams_bp.get("/<int:team_id>/export")
@roles_required("Admin")
def export_team(team_id):
    admin = get_current_user()
    team = _team_or_404(team_id, admin)
    if team is None:
        return jsonify({"error": "Team not found in your organization."}), 404
    file_format = (request.args.get("format") or "csv").lower()
    if file_format not in {"csv", "xlsx", "pdf"}:
        return jsonify({"error": "Choose CSV, XLSX, or PDF."}), 400
    rows = _export_rows(_team_data(team, admin))
    slug = re.sub(r"[^A-Za-z0-9_-]+", "-", team.name).strip("-") or f"team-{team.id}"
    if file_format == "csv":
        output = io.StringIO(newline="")
        csv.writer(output).writerows(rows)
        response = make_response(output.getvalue())
        response.headers["Content-Type"] = "text/csv; charset=utf-8"
        filename = f"{slug}-team-report.csv"
    elif file_format == "xlsx":
        response = make_response(_xlsx_bytes(rows))
        response.headers["Content-Type"] = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        filename = f"{slug}-team-report.xlsx"
    else:
        lines = [f"CleanTrack | Team report: {team.name}", f"Generated: {datetime.now(timezone.utc).isoformat()}", ""] + [" | ".join(row) for row in rows]
        response = make_response(_pdf_bytes(lines))
        response.headers["Content-Type"] = "application/pdf"
        filename = f"{slug}-team-report.pdf"
    response.headers["Content-Disposition"] = f'attachment; filename="{filename}"'
    response.headers["Cache-Control"] = "no-store"
    return response, 200
