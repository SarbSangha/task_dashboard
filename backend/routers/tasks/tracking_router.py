from fastapi import APIRouter

from routers import tasks_router as handlers


router = APIRouter(tags=["Tracking"])
router.add_api_route("/my-active", handlers.get_my_active_tasks_for_generation, methods=["GET"])
router.add_api_route("/all", handlers.get_all_user_tasks, methods=["GET"])
router.add_api_route("/{task_id}/actions/assign", handlers.assign_task_members, methods=["POST"])
router.add_api_route("/{task_id}/actions/submit", handlers.submit_task, methods=["POST"])
router.add_api_route("/{task_id}/actions/start", handlers.start_task_work, methods=["POST"])
router.add_api_route("/{task_id}/actions/approve", handlers.approve_task, methods=["POST"])
router.add_api_route("/{task_id}/actions/need-improvement", handlers.request_improvement, methods=["POST"])
router.add_api_route("/{task_id}/actions/withdraw-improvement", handlers.withdraw_improvement_request, methods=["POST"])
router.add_api_route("/{task_id}/stages/{stage_id}/submit", handlers.submit_task_stage, methods=["POST"])
router.add_api_route("/{task_id}/stages/{stage_id}/approve", handlers.approve_task_stage, methods=["POST"])
router.add_api_route("/{task_id}/stages/{stage_id}/request-improvement", handlers.request_stage_improvement, methods=["POST"])
router.add_api_route("/{task_id}/actions/forward", handlers.forward_task, methods=["POST"])
router.add_api_route("/{task_id}/actions/revoke", handlers.revoke_task, methods=["POST"])
router.add_api_route("/{task_id}/actions/hold", handlers.hold_task, methods=["POST"])
router.add_api_route("/{task_id}/actions/unhold", handlers.unhold_task, methods=["POST"])
router.add_api_route("/{task_id}/comments", handlers.add_comment, methods=["POST"])
router.add_api_route("/{task_id}/comments", handlers.get_comments, methods=["GET"])
router.add_api_route("/notifications/me", handlers.get_my_notifications, methods=["GET"])
router.add_api_route("/notifications/outbox-unread", handlers.get_outbox_unread_count, methods=["GET"])
router.add_api_route("/notifications/push/config", handlers.get_web_push_config, methods=["GET"])
router.add_api_route("/notifications/push/subscribe", handlers.subscribe_web_push, methods=["POST"])
router.add_api_route("/notifications/push/test", handlers.send_test_notification, methods=["POST"])
router.add_api_route("/notifications/push/unsubscribe", handlers.unsubscribe_web_push, methods=["POST"])
router.add_api_route("/notifications/read-all", handlers.mark_all_notifications_read, methods=["POST"])  # round 9 (PERF-F4-01)
router.add_api_route("/notifications/{notification_id}/read", handlers.mark_notification_read, methods=["POST"])
router.add_api_route("/notifications/{notification_id}", handlers.delete_notification, methods=["DELETE"])
router.add_api_route("/ws/ticket", handlers.ws_ticket, methods=["GET"])  # round 10: socket ticket for tabs without a stored token
router.add_api_websocket_route("/ws/notifications", handlers.notifications_ws)
