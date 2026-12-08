import hashlib
from datetime import datetime, timedelta

from sqlalchemy import event

import portal_auth
from models import (
    db, Executor, FileDocument, Task, YandexReport, YandexReportTaskLink,
)
from routes import _build_leaderboard_data, _latest_report_for_task, preload_latest_reports
from services.districts import DISTRICTS
from services.report_matcher import compute_district_completeness
from services.yandex_disk import _extract_sender_from_filename, build_districts_status


def _task(executor_id, title, status="В работе", days=10, item="1"):
    return Task(
        title=title,
        item_number=item,
        deadline=datetime.utcnow() + timedelta(days=days),
        status=status,
        file_hash=hashlib.md5(title.encode()).hexdigest(),
        executor_id=executor_id,
    )


def test_public_pages_keep_working_without_user_header(client):
    assert client.get("/task/").status_code == 200
    assert client.get("/task/dashboard").status_code == 200
    page = client.get("/task/leaderboard")
    assert page.status_code == 200
    assert "Светофор".encode() in page.data


def test_write_requires_user_and_admin_skips_permission_db(client, monkeypatch):
    def forbidden(*_args, **_kwargs):
        raise AssertionError("админ не должен ходить в user_permissions")

    monkeypatch.setattr(portal_auth, "_check_permission", forbidden)

    anonymous = client.post("/task/add", data={"executor": "Иванов"})
    assert anonymous.status_code == 403

    admin = client.post(
        "/task/add",
        data={"executor": "Иванов", "title": "Поручение", "deadline": "2026-12-01"},
        headers={"X-User-Id": "7", "X-User-Role": "admin", "X-User-Name": "admin"},
    )
    assert admin.status_code == 201


def test_viewer_without_permission_row_is_forbidden(client):
    viewer = client.post(
        "/task/add",
        data={"executor": "Иванов"},
        headers={"X-User-Id": "8", "X-User-Role": "viewer"},
    )
    assert viewer.status_code == 403


def test_dev_bypass_and_anonymous_read_if_authenticated(app, monkeypatch):
    monkeypatch.setattr(portal_auth, "DEV_AUTH_BYPASS", True)

    @portal_auth.require_write("tasks")
    def gated():
        return "ok"

    @portal_auth.require_read_if_authenticated("tasks")
    def soft():
        return "open"

    with app.test_request_context("/task/add", method="POST"):
        assert gated() == "ok"
        assert soft() == "open"

    monkeypatch.setattr(portal_auth, "DEV_AUTH_BYPASS", False)
    with app.test_request_context("/task/api/yandex/reports"):
        assert soft() == "open"


def test_dashboard_lists_document_without_loading_pdf_bytes(client, ctx):
    blob = b"%PDF-1.4 fake"
    with ctx.app_context():
        executor = Executor(name="Секретариат")
        db.session.add(executor)
        db.session.flush()
        document = FileDocument(
            filename="protocol.pdf",
            file_hash="abc",
            doc_number="12",
            file_data=blob,
        )
        db.session.add(document)
        db.session.flush()
        db.session.add(_task(executor.id, "Пункт", item="1.1"))
        db.session.query(Task).update({Task.document_id: document.id})
        db.session.commit()

    page = client.get("/task/dashboard")
    assert page.status_code == 200
    assert "protocol.pdf".encode() in page.data
    assert blob not in page.data


def test_latest_report_prefers_direct_link_and_batches_queries(ctx):
    district = next(iter(DISTRICTS))
    with ctx.app_context():
        executor = Executor(name=district)
        other = Executor(name="Не район")
        db.session.add_all([executor, other])
        db.session.flush()
        tasks = []
        for index in range(6):
            task = _task(executor.id, f"T{index}", item=str(index + 1))
            db.session.add(task)
            tasks.append(task)
        db.session.flush()
        older = YandexReport(
            filename="old.pdf",
            yandex_path="/old.pdf",
            file_hash="old-hash",
            task_id=tasks[0].id,
            executor_id=executor.id,
            received_at=datetime(2024, 1, 1),
        )
        newer_via_link = YandexReport(
            filename="new.pdf",
            yandex_path="/new.pdf",
            file_hash="new-hash",
            executor_id=executor.id,
            received_at=datetime(2026, 6, 1),
        )
        db.session.add_all([older, newer_via_link])
        db.session.flush()
        db.session.add(YandexReportTaskLink(report_id=newer_via_link.id, task_id=tasks[0].id))
        for task in tasks[1:]:
            report = YandexReport(
                filename=f"{task.id}.pdf",
                yandex_path=f"/{task.id}.pdf",
                file_hash=f"hash-{task.id}",
                task_id=task.id,
                executor_id=executor.id,
                received_at=datetime(2025, 5, task.id),
            )
            db.session.add(report)
        db.session.commit()
        task_id = tasks[0].id

        with ctx.test_request_context("/task/leaderboard"):
            queries = {"n": 0}

            def _count(*_args, **_kwargs):
                queries["n"] += 1

            event.listen(db.engine, "before_cursor_execute", _count)
            try:
                found = _latest_report_for_task(tasks[0])
                assert found.filename == "old.pdf"
                preload_latest_reports(task.id for task in tasks)
                assert _latest_report_for_task(tasks[0]).filename == "old.pdf"
                leaders, _stats = _build_leaderboard_data()
            finally:
                event.remove(db.engine, "before_cursor_execute", _count)

        assert queries["n"] < 15
        assert any(row["name"] == district and row["total"] == 6 for row in leaders)
        rows = compute_district_completeness()
        district_row = next(row for row in rows if row["name"] == district)
        assert district_row["verified"] == 6
        assert district_row["total"] == 6


def test_yandex_reports_shape_and_optional_page(client, ctx):
    with ctx.app_context():
        executor = Executor(name="Район")
        db.session.add(executor)
        db.session.flush()
        current = YandexReport(
            filename="a.pdf", yandex_path="/a.pdf", file_hash="a",
            executor_id=executor.id, received_at=datetime(2026, 1, 2),
            items_matched=1, parsed_item_numbers="[]",
        )
        older = YandexReport(
            filename="b.pdf", yandex_path="/b.pdf", file_hash="b",
            executor_id=executor.id, received_at=datetime(2026, 1, 1),
        )
        archived = YandexReport(
            filename="c.pdf", yandex_path="/c.pdf", file_hash="c",
            executor_id=executor.id, received_at=datetime(2025, 1, 1),
            superseded_by_id=None,
        )
        db.session.add_all([current, older, archived])
        db.session.flush()
        archived.superseded_by_id = current.id
        db.session.commit()

    full = client.get("/task/api/yandex/reports")
    assert full.status_code == 200
    names = [row["filename"] for row in full.get_json()]
    assert names == ["a.pdf", "b.pdf"]
    assert "avg_confidence" in full.get_json()[0]

    archived_rows = client.get("/task/api/yandex/reports?include_archived=1").get_json()
    assert [row["filename"] for row in archived_rows] == ["a.pdf", "b.pdf", "c.pdf"]

    page = client.get("/task/api/yandex/reports?limit=1&offset=1").get_json()
    assert [row["filename"] for row in page] == ["b.pdf"]


def test_sender_and_district_status_from_listing():
    assert _extract_sender_from_filename("random_file.pdf") is None
    assert _extract_sender_from_filename("Иванов_отчет_2026.pdf") == "Иванов"
    district = next(iter(DISTRICTS))
    rows = build_districts_status(
        [{"name": "report.pdf", "_folder_sender": district}],
        errors={"Алданский район": "timeout"} if district != "Алданский район" else {},
    )
    by_name = {row["name"]: row for row in rows}
    assert by_name[district]["status"] == "ok"
    assert by_name[district]["file_count"] == 1
    assert len(rows) == len(DISTRICTS)


def test_indexes_exist_for_hot_lookups(ctx):
    from sqlalchemy import inspect
    with ctx.app_context():
        indexes = inspect(db.engine).get_indexes("tasks")
        columns = {tuple(item["column_names"]) for item in indexes}
        assert ("executor_id",) in columns
        assert ("status",) in columns
        report_indexes = inspect(db.engine).get_indexes("yandex_reports")
        report_columns = {tuple(item["column_names"]) for item in report_indexes}
        assert ("task_id",) in report_columns
