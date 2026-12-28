"""Routes only within the existing authenticated PC70 listener. No bind or live installer."""
from control_gateway import Handler
import startup_gate
import slack_q4

class SlackIngress:
    def __init__(self,root,transport,codec,publisher,client_ip,owner,resource_status,audit,admission):
        self.service=slack_q4.build(root,transport,codec,publisher,client_ip,owner,resource_status,audit)
        self.admission=admission
        self.ip=client_ip

    def route(self,h):
        if not h.path.startswith('/v1/slack/'):
            return h.send_json(404,{'error':'route'})
        if (h.client_address[0]!=self.ip or not h.allowed()
            or h.server.slack_service is not self.service
            or len(h.headers.get_all('X-LocalBrain-Approval-Owner',[]))!=1):
            return h.send_json(403,{'error':'host_only'})
        if not startup_gate.opened():
            return h.send_json(503,{'error':'activation_held'})
        # Read-only status and cancellation must remain available while draining.
        if h.path in ('/v1/slack/status','/v1/slack/cancel','/v1/slack/capabilities'):
            return Handler.slack_request(h)
        with self.admission.enter() as accepted:
            if not accepted:return h.send_json(503,{'error':'admission_held'})
            return Handler.slack_request(h)
