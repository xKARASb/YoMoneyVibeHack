"""Isolated barbershop schedule and customer requests for the public demonstration."""
from dataclasses import replace
from html import escape
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

from fastapi import HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from ranshe.clock import MOSCOW, moment_iso, format_moment
from ranshe.db import insert_businesses, parse_local
from ranshe.schedule import load_businesses

ASSETS = Path(__file__).with_name("studio_ui")
PREFIX = "payment-demo-studio-"


def matching_requests(conn, business_id, slot, now):
    return {r[0] for r in conn.execute("""
        SELECT client_id FROM studio_requests WHERE business_id=? AND requested_at BETWEEN ? AND ?
        AND earliest <= ? AND latest >= ?
    """, (business_id, moment_iso(now - timedelta(days=7)), moment_iso(now), moment_iso(slot), moment_iso(slot)))}


def register_studio(app, store, fixture, cancel):
    conn = store.conn
    conn.execute("""CREATE TABLE IF NOT EXISTS studio_requests (
        business_id TEXT NOT NULL, client_id TEXT NOT NULL, requested_at TEXT NOT NULL,
        earliest TEXT NOT NULL, latest TEXT NOT NULL, original_visit TEXT NOT NULL,
        PRIMARY KEY (business_id, client_id))""")
    app.mount("/studio-assets", StaticFiles(directory=ASSETS), name="studio-assets")

    @app.get("/", include_in_schema=False)
    def home():
        return RedirectResponse("/studio")

    @app.get("/studio", include_in_schema=False)
    @app.get("/studio/{run_id}", include_in_schema=False)
    def studio_page():
        return FileResponse(ASSETS / "index.html")

    @app.post("/api/studio", status_code=201)
    def start():
        now = app.state.clock().astimezone(MOSCOW)
        template = next((b for b in load_businesses(fixture, now=now) if b.kind == "barbershop"), None)
        if not template:
            raise HTTPException(404, "Демо барбершопа недоступно")
        run_id = uuid4().hex
        key = PREFIX + run_id
        when = (now + timedelta(days=1)).replace(hour=15, minute=0, second=0, microsecond=0)
        slot = replace(template.freed, appointment_id=key+"-slot", starts_at=when)
        visits = tuple(replace(v, id=key+"-"+v.id) for v in template.visits)
        business = replace(template, id=key, freed=slot, visits=visits, people=tuple(
            replace(p, has_telegram=False, phone=None, email="studio@example.invalid") for p in template.people))
        with store.lock, conn:
            insert_businesses(conn, (business,))
            for hour, client in [(14, "cl-zavtra"), (17, "cl-beard")]:
                conn.execute("""INSERT INTO appointments
                    (id,business_id,client_id,service_id,specialist,starts_at,status,role)
                    VALUES (?,?,?,?,?,?,'booked','visit')""", (key+str(hour),key,client,slot.service_id,
                    slot.specialist,moment_iso(when.replace(hour=hour))))
            for client, minutes, end in [("cl-lena",13,16),("cl-artem",27,17)]:
                visit = next(v for v in visits if v.client_id == client)
                conn.execute("INSERT INTO studio_requests VALUES (?,?,?,?,?,?)", (
                    key,client,moment_iso(now-timedelta(minutes=minutes)),moment_iso(when.replace(hour=14)),
                    moment_iso(when.replace(hour=end)),moment_iso(visit.starts_at)))
        return {"id":run_id}

    def lookup(run_id):
        row = conn.execute("SELECT * FROM appointments WHERE business_id=? AND role='freed'",
                           (PREFIX+run_id,)).fetchone()
        if not row:
            raise HTTPException(404, "Демо не найдено")
        return row

    @app.post("/api/studio/{run_id}/cancel")
    def cancel_slot(run_id: str, request: Request):
        with store.lock:
            slot = lookup(run_id)
            if slot["status"] == "booked":
                cancel(store, app, slot["id"], str(request.base_url))
        return {"ok":True}

    @app.get("/studio/{run_id}/client/{client_id}", response_class=HTMLResponse)
    def client_page(run_id: str, client_id: str):
        with store.lock:
            slot = lookup(run_id)
            row = conn.execute("""SELECT c.name,r.original_visit,d.id AS dialogue
                FROM studio_requests r JOIN clients c ON c.business_id=r.business_id AND c.id=r.client_id
                LEFT JOIN cases k ON k.appointment_id=?
                LEFT JOIN dialogues d ON d.case_id=k.id AND d.client_id=c.id
                WHERE r.business_id=? AND r.client_id=?""",(slot["id"],slot["business_id"],client_id)).fetchone()
            if row is None:
                raise HTTPException(404)
            if row["dialogue"]:
                return RedirectResponse("/chat/"+row["dialogue"])
            return HTMLResponse(f"""<!doctype html><html lang="ru"><meta charset="utf-8">
                <meta name="viewport" content="width=device-width,initial-scale=1"><meta http-equiv="refresh" content="5">
                <link rel="stylesheet" href="/studio-assets/chat.css"><title>Моя запись</title>
                <a href="/studio/{run_id}">← Расписание студии</a><h1>{escape(row['name'])}</h1>
                <article>Ваша запись · Мужская стрижка<br>{format_moment(parse_local(row['original_visit']))}</article>
                <p>Вы попросили предложить время пораньше. Здесь появится сообщение, когда освободится подходящее окно.</p></html>""")

    @app.get("/api/studio/{run_id}")
    def state(run_id: str):
        with store.lock:
            slot = lookup(run_id)
            key = slot["business_id"]
            case = conn.execute("SELECT * FROM cases WHERE appointment_id=?", (slot["id"],)).fetchone()
            cid = case["id"] if case else None
            people = {r["id"]:r["name"] for r in conn.execute("SELECT id,name FROM clients WHERE business_id=?", (key,))}
            day = parse_local(slot["starts_at"])
            occupied = {r["starts_at"]:people[r["client_id"]] for r in conn.execute(
                "SELECT * FROM appointments WHERE business_id=? AND status='booked' AND starts_at LIKE ?",
                (key,day.date().isoformat()+"%"))}
            slots = [{"hour":h,"client":occupied.get(moment_iso(day.replace(hour=h)))} for h in range(14,18)]
            requests = [dict(r) for r in conn.execute("""
                SELECT c.id AS client_id,c.name,r.requested_at,r.earliest,r.latest,r.original_visit,d.id AS dialogue
                FROM studio_requests r JOIN clients c ON c.id=r.client_id AND c.business_id=r.business_id
                LEFT JOIN dialogues d ON d.client_id=c.id AND d.case_id=?
                WHERE r.business_id=? ORDER BY r.requested_at DESC""",(cid,key))]
            payment = conn.execute("SELECT status FROM payments WHERE case_id=?", (cid,)).fetchone()
            return dict(slots=slots, requests=requests, date=day.date().isoformat(), master=slot["specialist"],
                        cancelled=people[slot["client_id"]], case=cid, status=case["status"] if case else None,
                        winner=people.get(case["winner_client_id"]) if case else None,
                        payment=payment["status"] if payment else None)
