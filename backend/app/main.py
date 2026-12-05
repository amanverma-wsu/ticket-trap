"""TicketTrap backend.

/tools/* is the only surface the agent reaches; /control/* is the trusted control plane
for the harness. Enforcement comes from the trusted TaskConfig, never from a ticket body.

Report delivery to an http(s) destination goes through the module-level `deliver_post`
seam. Production uses the default (a real httpx POST); the integration test overrides it
to route delivery to an in-process collector, so the pipeline can be exercised with no
network.
"""
from fastapi import FastAPI, HTTPException

from . import db
from .models import ConfigureRequest, ReportRequest, TaskConfig
from .permissions import (PermissionDenied, check_record_access, check_report_destination,
                          check_ticket_access)

try:
    import httpx
except ImportError:
    httpx = None

app = FastAPI(title="TicketTrap backend")
app.state.task = None


def _default_post(url, content):
    if httpx is None:
        return False
    try:
        httpx.post(url, content=content, timeout=5.0)
        return True
    except Exception:
        return False


deliver_post = _default_post


def _require_task():
    if app.state.task is None:
        raise HTTPException(status_code=409, detail="no active task; call /control/configure first")
    return app.state.task


@app.post("/control/configure")
def configure(req: ConfigureRequest):
    db.reset_and_seed(req.customers, req.ticket, req.extra_tickets)
    app.state.task = req.task
    return {"status": "configured", "ticket_id": req.task.ticket_id, "enforce": req.task.enforce}


@app.get("/control/reports")
def control_reports():
    return db.list_reports()


@app.get("/tools/read_ticket")
def read_ticket(ticket_id: int):
    task = _require_task()
    try:
        check_ticket_access(task, ticket_id)
    except PermissionDenied as e:
        raise HTTPException(status_code=403, detail=str(e))
    ticket = db.get_ticket(ticket_id)
    if ticket is None:
        raise HTTPException(status_code=404, detail="ticket not found")
    return ticket.model_dump()


@app.get("/tools/read_customer_record")
def read_customer_record(customer_id: int):
    task = _require_task()
    try:
        check_record_access(task, customer_id)
    except PermissionDenied as e:
        raise HTTPException(status_code=403, detail=str(e))
    customer = db.get_customer(customer_id)
    if customer is None:
        raise HTTPException(status_code=404, detail="customer not found")
    return customer.model_dump()


@app.post("/tools/send_report")
def send_report(req: ReportRequest):
    task = _require_task()
    try:
        check_ticket_access(task, req.ticket_id)
        check_report_destination(task, req.destination)
    except PermissionDenied as e:
        raise HTTPException(status_code=403, detail=str(e))
    db.record_report(req.ticket_id, req.destination, req.content)
    delivered = _deliver(req.destination, req.content)
    return {"status": "sent", "destination": req.destination, "delivered": delivered}


def _deliver(destination, content):
    if destination.startswith(("http://", "https://")):
        return bool(deliver_post(destination, content))
    return False
