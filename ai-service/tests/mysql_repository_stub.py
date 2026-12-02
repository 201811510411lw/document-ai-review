class StubMySQLCursor:
    def __init__(self, storage):
        self.storage = storage
        self.result = None
        self.rowcount = 0

    def execute(self, sql, params=None):
        compact = " ".join(sql.split()).lower()
        params = params or ()
        placeholder_count = sql.count("%s")
        statement = " ".join(compact.split()[:3])
        assert placeholder_count == len(params), (
            f"{statement}: SQL placeholder count {placeholder_count} does not match "
            f"parameter count {len(params)}"
        )
        self.storage["executed_sql"].append(sql)
        self.rowcount = 0
        if compact.startswith("create table"):
            return
        if compact.startswith("create index"):
            return
        if compact.startswith("alter table"):
            return
        if compact.startswith("delete from "):
            table = compact.split()[2]
            if table in self.storage:
                row = self.storage[table].get(params[0])
                payload_matches = (
                    "and payload_json = cast(%s as json)" not in compact
                    or (row is not None and row.get("payload_json") == params[1])
                )
                if payload_matches:
                    self.rowcount = int(
                        self.storage[table].pop(params[0], None) is not None
                    )
            return
        if compact.startswith("insert ignore into review_results"):
            if params[0] in self.storage["review_results"]:
                return
            self.storage["review_results"][params[0]] = {
                "task_id": params[0],
                "payload_json": params[1],
                "created_at": params[2],
            }
            self.rowcount = 1
            return
        if compact.startswith("insert into review_results"):
            self.storage["review_results"][params[0]] = {
                "task_id": params[0],
                "payload_json": params[1],
                "created_at": params[2],
            }
            self.rowcount = 1
            return
        if compact.startswith("insert into review_summary_index"):
            keys = [
                "task_id", "document_type", "supplier_name", "credit_code", "review_status",
                "risk_level", "needs_manual_review", "summary", "source_record_id",
                "source_created_at", "source_attachment_ref_id", "source_url", "valid_to",
                "expire_status", "expire_days_remaining",
                "manual_review_decision", "frontend_status", "source_system", "search_text",
                "extracted_fields_json", "normalized_fields_json", "source_evidence_json",
                "rule_results_json", "created_at", "updated_at",
            ]
            self.storage["review_summary_index"][params[0]] = dict(zip(keys, params))
            return
        if compact.startswith("select count(*) as total from review_summary_index"):
            self.result = {"total": len(_filter_frontend_summary_rows(self.storage, compact, params))}
            return
        if compact.startswith("select count(*) as total from review_results"):
            self.result = {"total": len(self.storage["review_results"])}
            return
        if compact.startswith("select results.task_id, results.payload_json from review_results as results left join review_summary_index"):
            indexed = self.storage["review_summary_index"]
            self.storage["summary_backfill_queries"] += 1
            last_task_id = str(params[0]) if params else ""
            rows = [
                row for task_id, row in self.storage["review_results"].items()
                if task_id > last_task_id
                and (task_id not in indexed or indexed[task_id].get("frontend_status") is None)
            ]
            rows.sort(key=lambda row: row["task_id"])
            if "limit %s" in compact:
                rows = rows[: int(params[1])]
            self.result = rows
            return
        if compact.startswith("select * from review_summary_index"):
            rows = _filter_frontend_summary_rows(self.storage, compact, params)
            if "limit %s offset %s" in compact:
                rows = rows[params[-1]:params[-1] + params[-2]]
            self.result = rows
            return
        if compact.startswith("select review_status, risk_level, needs_manual_review, document_type, created_at from review_summary_index"):
            self.result = _filter_review_summary_rows(self.storage, compact, params)
            return
        if compact.startswith("select count(*) as total, sum(case when review_status"):
            filter_compact = compact.replace(
                "sum(case when created_at >= %s then 1 else 0 end) as today_reviewed",
                "",
            )
            rows = _filter_review_summary_rows(self.storage, filter_compact, params[1:])
            today = str(params[0])
            self.result = {
                "total": len(rows),
                "reviewed": sum(row.get("review_status") == "REVIEWED" for row in rows),
                "pending_manual_review": sum(bool(row.get("needs_manual_review")) for row in rows),
                "high_risk": sum(row.get("risk_level") == "HIGH" for row in rows),
                "today_reviewed": sum(str(row.get("created_at") or "") >= today for row in rows),
            }
            return
        if compact.startswith("select count(*) as total, sum(case when frontend_status"):
            rows = _filter_frontend_summary_rows(self.storage, compact, params)
            self.result = {
                "total": len(rows),
                "pending": sum(row.get("frontend_status") == "pending" for row in rows),
                "confirmed": sum(row.get("frontend_status") == "confirmed" for row in rows),
                "flagged": sum(
                    row.get("frontend_status") == "flagged" or row.get("risk_level") == "HIGH"
                    for row in rows
                ),
            }
            return
        if compact.startswith("select document_type, count(*) as total from review_summary_index"):
            rows = _filter_review_summary_rows(self.storage, compact, params)
            counts = {}
            for row in rows:
                counts[row.get("document_type") or "unknown"] = counts.get(row.get("document_type") or "unknown", 0) + 1
            self.result = [{"document_type": key, "total": value} for key, value in counts.items()]
            return
        if compact.startswith("select payload_json from review_results"):
            if "where task_id = %s" in compact:
                self.result = self.storage["review_results"].get(params[0])
            else:
                self.result = list(self.storage["review_results"].values())
            return
        if (
            compact.startswith("update review_results set payload_json")
            and "and payload_json = cast(%s as json)" in compact
        ):
            row = self.storage["review_results"].get(params[2])
            if row is not None and row["payload_json"] == params[3]:
                row["payload_json"] = params[0]
                row["created_at"] = params[1]
                self.rowcount = 1
            return
        if compact.startswith("update review_results set payload_json"):
            row = self.storage["review_results"].get(params[-1])
            if row is not None:
                row["payload_json"] = params[0]
                if len(params) == 3:
                    row["created_at"] = params[1]
            return
        if compact.startswith("update review_summary_index set review_status"):
            row = self.storage["review_summary_index"].get(params[-1])
            if row is not None:
                if len(params) >= 6:
                    row.update({
                        "review_status": params[0],
                        "needs_manual_review": params[1],
                        "manual_review_decision": params[2],
                        "frontend_status": params[3],
                        "updated_at": params[4],
                    })
                else:
                    row.update({
                        "review_status": params[0],
                        "needs_manual_review": params[1],
                        "updated_at": params[2],
                    })
            return
        if compact.startswith("insert into business_license_reviews"):
            keys = [
                "task_id",
                "source_record_id",
                "source_created_at",
                "source_attachment_ref_id",
                "source_url",
                "tenant",
                "document_type",
                "business_name",
                "credit_code",
                "business_address",
                "legal_person",
                "valid_from",
                "valid_to",
                "issue_authority",
                "issue_date",
                "review_status",
                "risk_level",
                "needs_manual_review",
                "summary",
                "rule_results_json",
                "extracted_fields_json",
                "normalized_fields_json",
                "extraction_metadata_json",
                "source_evidence_json",
                "created_at",
                "updated_at",
            ]
            self.storage["business_license_reviews"][params[0]] = dict(zip(keys, params))
            return
        if compact.startswith("insert into food_license_reviews"):
            keys = [
                "task_id",
                "source_record_id",
                "source_created_at",
                "source_attachment_ref_id",
                "source_url",
                "tenant",
                "document_type",
                "subject_name",
                "credit_code",
                "license_no",
                "business_address",
                "legal_person",
                "business_items_json",
                "valid_from",
                "valid_to",
                "issue_authority",
                "issue_date",
                "review_status",
                "risk_level",
                "needs_manual_review",
                "summary",
                "rule_results_json",
                "extracted_fields_json",
                "normalized_fields_json",
                "extraction_metadata_json",
                "source_evidence_json",
                "created_at",
                "updated_at",
            ]
            self.storage["food_license_reviews"][params[0]] = dict(zip(keys, params))
            return
        if compact.startswith("insert into food_production_license_reviews"):
            keys = [
                "task_id",
                "source_record_id",
                "source_created_at",
                "source_attachment_ref_id",
                "source_url",
                "tenant",
                "document_type",
                "supplier_name",
                "credit_code",
                "review_status",
                "risk_level",
                "needs_manual_review",
                "summary",
                "rule_results_json",
                "extracted_fields_json",
                "normalized_fields_json",
                "extraction_metadata_json",
                "source_evidence_json",
                "created_at",
                "updated_at",
            ]
            self.storage["food_production_license_reviews"][params[0]] = dict(zip(keys, params))
            return
        if compact.startswith("insert into tobacco_license_reviews"):
            keys = [
                "task_id",
                "source_record_id",
                "source_created_at",
                "source_attachment_ref_id",
                "source_url",
                "tenant",
                "document_type",
                "subject_name",
                "business_address",
                "legal_person",
                "license_no",
                "valid_from",
                "valid_to",
                "review_status",
                "risk_level",
                "needs_manual_review",
                "summary",
                "rule_results_json",
                "extracted_fields_json",
                "normalized_fields_json",
                "extraction_metadata_json",
                "source_evidence_json",
                "created_at",
                "updated_at",
            ]
            self.storage["tobacco_license_reviews"][params[0]] = dict(zip(keys, params))
            return
        if compact.startswith("insert into tobacco_consistency_reviews"):
            keys = [
                "task_id",
                "source_record_id",
                "source_created_at",
                "source_attachment_ref_id",
                "source_url",
                "tenant",
                "document_type",
                "subject_name",
                "review_status",
                "risk_level",
                "needs_manual_review",
                "summary",
                "rule_results_json",
                "comparison_json",
                "business_license_fields_json",
                "tobacco_license_fields_json",
                "source_evidence_json",
                "manual_review_status",
                "manual_review_decision",
                "manual_review_comment",
                "manual_review_reviewer_id",
                "manual_review_reviewer_username",
                "manual_review_reviewed_at",
                "created_at",
                "updated_at",
            ]
            self.storage["tobacco_consistency_reviews"][params[0]] = dict(zip(keys, params))
            return
        if compact.startswith("select * from business_license_reviews"):
            self.result = self.storage["business_license_reviews"].get(params[0])
            return
        if compact.startswith("select * from food_license_reviews"):
            self.result = self.storage["food_license_reviews"].get(params[0])
            return
        if compact.startswith("select * from food_production_license_reviews"):
            self.result = self.storage["food_production_license_reviews"].get(params[0])
            return
        if compact.startswith("select * from tobacco_license_reviews"):
            self.result = self.storage["tobacco_license_reviews"].get(params[0])
            return
        if compact.startswith("select * from tobacco_consistency_reviews"):
            self.result = self.storage["tobacco_consistency_reviews"].get(params[0])
            return
        if compact.startswith("select task_id from business_license_reviews"):
            row = self.storage["business_license_reviews"].get(params[0])
            self.result = {"task_id": params[0]} if row is not None else None
            return
        if compact.startswith("select task_id from food_license_reviews"):
            row = self.storage["food_license_reviews"].get(params[0])
            self.result = {"task_id": params[0]} if row is not None else None
            return
        if compact.startswith("select task_id from food_production_license_reviews"):
            row = self.storage["food_production_license_reviews"].get(params[0])
            self.result = {"task_id": params[0]} if row is not None else None
            return
        if compact.startswith("select task_id from tobacco_license_reviews"):
            row = self.storage["tobacco_license_reviews"].get(params[0])
            self.result = {"task_id": params[0]} if row is not None else None
            return
        if compact.startswith("select task_id from tobacco_consistency_reviews"):
            row = self.storage["tobacco_consistency_reviews"].get(params[0])
            self.result = {"task_id": params[0]} if row is not None else None
            return
        if compact.startswith("select task_id from product_report_reviews"):
            row = self.storage["product_report_reviews"].get(params[0])
            self.result = {"task_id": params[0]} if row is not None else None
            return
        if compact.startswith("update business_license_reviews set review_status"):
            row = self.storage["business_license_reviews"].get(params[-1])
            if row is not None:
                row.update(
                    {
                        "review_status": params[0],
                        "needs_manual_review": params[1],
                        "manual_review_status": params[2],
                        "manual_review_decision": params[3],
                        "manual_review_comment": params[4],
                        "manual_review_reviewer_id": params[5],
                        "manual_review_reviewer_username": params[6],
                        "manual_review_reviewed_at": params[7],
                        "updated_at": params[8],
                    }
                )
            return
        if compact.startswith("update food_license_reviews set review_status"):
            row = self.storage["food_license_reviews"].get(params[-1])
            if row is not None:
                row.update(
                    {
                        "review_status": params[0],
                        "needs_manual_review": params[1],
                        "manual_review_status": params[2],
                        "manual_review_decision": params[3],
                        "manual_review_comment": params[4],
                        "manual_review_reviewer_id": params[5],
                        "manual_review_reviewer_username": params[6],
                        "manual_review_reviewed_at": params[7],
                        "updated_at": params[8],
                    }
                )
            return
        if compact.startswith("update food_production_license_reviews set review_status"):
            row = self.storage["food_production_license_reviews"].get(params[-1])
            if row is not None:
                row.update(
                    {
                        "review_status": params[0],
                        "needs_manual_review": params[1],
                        "manual_review_status": params[2],
                        "manual_review_decision": params[3],
                        "manual_review_comment": params[4],
                        "manual_review_reviewer_id": params[5],
                        "manual_review_reviewer_username": params[6],
                        "manual_review_reviewed_at": params[7],
                        "updated_at": params[8],
                    }
                )
            return
        if compact.startswith("update tobacco_license_reviews set review_status"):
            row = self.storage["tobacco_license_reviews"].get(params[-1])
            if row is not None:
                row.update(
                    {
                        "review_status": params[0],
                        "needs_manual_review": params[1],
                        "manual_review_status": params[2],
                        "manual_review_decision": params[3],
                        "manual_review_comment": params[4],
                        "manual_review_reviewer_id": params[5],
                        "manual_review_reviewer_username": params[6],
                        "manual_review_reviewed_at": params[7],
                        "updated_at": params[8],
                    }
                )
            return
        if compact.startswith("update tobacco_consistency_reviews set review_status"):
            row = self.storage["tobacco_consistency_reviews"].get(params[-1])
            if row is not None:
                row.update(
                    {
                        "review_status": params[0],
                        "needs_manual_review": params[1],
                        "manual_review_status": params[2],
                        "manual_review_decision": params[3],
                        "manual_review_comment": params[4],
                        "manual_review_reviewer_id": params[5],
                        "manual_review_reviewer_username": params[6],
                        "manual_review_reviewed_at": params[7],
                        "updated_at": params[8],
                    }
                )
            return
        if compact.startswith("update product_report_reviews set review_status"):
            row = self.storage["product_report_reviews"].get(params[-1])
            if row is not None:
                row.update(
                    {
                        "review_status": params[0],
                        "needs_manual_review": params[1],
                        "manual_review_status": params[2],
                        "manual_review_decision": params[3],
                        "manual_review_comment": params[4],
                        "manual_review_reviewer_id": params[5],
                        "manual_review_reviewer_username": params[6],
                        "manual_review_reviewed_at": params[7],
                        "updated_at": params[8],
                    }
                )
            return
        if compact.startswith("insert into business_license_review_audit_events"):
            self.storage["business_license_review_audit_events"].append(
                {
                    "id": len(self.storage["business_license_review_audit_events"]) + 1,
                    "task_id": params[0],
                    "event_type": params[1],
                    "message": params[2],
                    "occurred_at": params[3],
                    "actor_id": params[4],
                    "actor_username": params[5],
                    "details_json": params[6],
                }
            )
            return
        if compact.startswith("insert into wecom_notification_queue"):
            row_id = len(self.storage["wecom_notification_queue"]) + 1
            self.lastrowid = row_id
            self.storage["wecom_notification_queue"].append(
                {
                    "id": row_id,
                    "channel": params[0],
                    "status": params[1],
                    "template": params[2],
                    "to_user_ids_json": params[3],
                    "recipient_names_json": params[4],
                    "message": params[5],
                    "task_id": params[6],
                    "document_type": params[7],
                    "detail_url": params[8],
                    "attempts": params[9],
                    "error": params[10],
                    "next_retry_at": params[11],
                    "created_at": params[12],
                    "updated_at": params[13],
                }
            )
            return
        if compact.startswith("insert into frontend_settings"):
            self.storage["frontend_settings"][params[0]] = {
                "setting_key": params[0],
                "value_json": params[1],
                "updated_at": params[2],
            }
            return
        if compact.startswith("select value_json from frontend_settings"):
            self.result = self.storage["frontend_settings"].get(params[0])
            return
        if compact.startswith("select event_type, message, occurred_at"):
            rows = [
                row
                for row in self.storage["business_license_review_audit_events"]
                if row["task_id"] == params[0]
            ]
            self.result = sorted(rows, key=lambda row: (row["occurred_at"], row["id"]))
            return
        if compact.startswith("select count(*) as total from business_license_reviews"):
            rows = _filter_business_license_rows(self.storage, params)
            self.result = {"total": len(rows)}
            return
        if compact.startswith("select count(*) as total, sum(case when date(created_at)"):
            rows = _filter_business_license_rows(self.storage, params)
            self.result = {
                "total": len(rows),
                "today_reviewed": sum(1 for row in rows if _is_today(row.get("created_at"))),
                "pending_manual_review": sum(
                    1 for row in rows if int(row.get("needs_manual_review") or 0) == 1
                ),
                "high_risk": sum(1 for row in rows if row.get("risk_level") == "HIGH"),
                "reviewed": sum(1 for row in rows if row.get("review_status") == "REVIEWED"),
            }
            return
        if (
            compact.startswith("select task_id, source_record_id")
            and "from product_report_reviews" in compact
            and "limit %s offset %s" not in compact
        ):
            self.result = list(self.storage["product_report_reviews"].values())
            return
        if (
            compact.startswith("select task_id, source_record_id")
            and "from food_license_reviews" in compact
            and "limit %s offset %s" not in compact
        ):
            self.result = list(self.storage["food_license_reviews"].values())
            return
        if (
            compact.startswith("select task_id, source_record_id")
            and "from food_production_license_reviews" in compact
            and "limit %s offset %s" not in compact
        ):
            self.result = list(self.storage["food_production_license_reviews"].values())
            return
        if (
            compact.startswith("select task_id, source_record_id")
            and "from tobacco_license_reviews" in compact
            and "limit %s offset %s" not in compact
        ):
            self.result = list(self.storage["tobacco_license_reviews"].values())
            return
        if (
            compact.startswith("select task_id, source_record_id")
            and "from tobacco_consistency_reviews" in compact
            and "limit %s offset %s" not in compact
        ):
            self.result = list(self.storage["tobacco_consistency_reviews"].values())
            return
        if (
            compact.startswith("select task_id, source_record_id")
            and "from business_license_reviews" in compact
            and "limit %s offset %s" not in compact
        ):
            self.result = list(self.storage["business_license_reviews"].values())
            return
        if compact.startswith("select task_id, source_record_id") and "limit %s offset %s" in compact:
            rows = _filter_business_license_rows(self.storage, params[:-2])
            rows = sorted(
                rows,
                key=lambda row: (row.get("created_at") or "", row.get("task_id") or ""),
                reverse=True,
            )
            limit = int(params[-2])
            offset = int(params[-1])
            self.result = rows[offset : offset + limit]
            return
        if compact.startswith("insert into product_report_reviews"):
            keys = [
                "task_id",
                "source_record_id",
                "source_created_at",
                "source_attachment_ref_id",
                "source_url",
                "tenant",
                "document_type",
                "report_no",
                "product_name",
                "sample_name",
                "vendor_name",
                "vendor_name_extracted",
                "entrusting_party",
                "manufacturer_name",
                "batch_no",
                "production_date",
                "issue_date",
                "sign_date",
                "approval_date",
                "valid_to",
                "inspection_conclusion",
                "inspection_result",
                "review_status",
                "risk_level",
                "needs_manual_review",
                "summary",
                "rule_results_json",
                "extraction_metadata_json",
                "source_evidence_json",
                "created_at",
                "updated_at",
            ]
            self.storage["product_report_reviews"][params[0]] = dict(zip(keys, params))
            return
        if compact.startswith("delete from product_report_inspection_items"):
            self.storage["product_report_inspection_items"][params[0]] = []
            return
        if compact.startswith("insert into product_report_inspection_items"):
            task_id = params[0]
            self.storage["product_report_inspection_items"].setdefault(task_id, []).append(
                {
                    "task_id": task_id,
                    "item_index": params[1],
                    "item_name": params[2],
                    "item_result": params[3],
                    "item_payload_json": params[4],
                }
            )
            return
        if compact.startswith("select * from product_report_reviews"):
            self.result = self.storage["product_report_reviews"].get(params[0])
            return
        if compact.startswith("select item_index, item_name, item_result, item_payload_json"):
            self.result = sorted(
                self.storage["product_report_inspection_items"].get(params[0], []),
                key=lambda row: row["item_index"],
            )
            return
        raise AssertionError(f"Unexpected SQL: {sql}")

    def fetchone(self):
        return self.result

    def fetchall(self):
        return self.result or []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class StubMySQLConnection:
    def __init__(self, storage):
        self.storage = storage
        self.closed = False
        self.commits = 0
        self.rollbacks = 0

    def cursor(self):
        return StubMySQLCursor(self.storage)

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def close(self):
        self.closed = True

    def ping(self, reconnect=False):
        return None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False


def install_mysql_repository_stub(monkeypatch):
    from app.repositories import (
        build_review_result_repository_from_env,
        reset_review_result_repository_cache,
    )
    from app.services import review_service as review_service_module

    reset_review_result_repository_cache()
    storage = {
        "executed_sql": [],
        "review_results": {},
        "review_summary_index": {},
        "summary_backfill_queries": 0,
        "business_license_reviews": {},
        "business_license_review_audit_events": [],
        "wecom_notification_queue": [],
        "frontend_settings": {},
        "food_license_reviews": {},
        "food_production_license_reviews": {},
        "tobacco_license_reviews": {},
        "tobacco_consistency_reviews": {},
        "product_report_reviews": {},
        "product_report_inspection_items": {},
        "connections": [],
    }

    def connect(**kwargs):
        storage["connect_kwargs"] = kwargs
        connection = StubMySQLConnection(storage)
        storage["connections"].append(connection)
        return connection

    monkeypatch.setattr("app.repositories.review_result_repository.pymysql.connect", connect)
    reset_review_result_repository_cache()
    review_service_module.review_service.repository = build_review_result_repository_from_env()
    return storage


def _filter_business_license_rows(storage, params):
    rows = list(storage["business_license_reviews"].values())
    if not params:
        return rows

    sql = " ".join(storage["executed_sql"][-1].split()).lower()
    param_index = 0
    if "business_name like %s" in sql:
        expected = str(params[param_index]).strip("%")
        rows = [row for row in rows if expected in str(row.get("business_name") or "")]
        param_index += 1
    if "credit_code like %s" in sql:
        expected = str(params[param_index]).strip("%").upper()
        rows = [row for row in rows if expected in str(row.get("credit_code") or "").upper()]
        param_index += 1
    if "risk_level = %s" in sql:
        expected = params[param_index]
        rows = [row for row in rows if row.get("risk_level") == expected]
        param_index += 1
    if "review_status = %s" in sql:
        expected = params[param_index]
        rows = [row for row in rows if row.get("review_status") == expected]
        param_index += 1
    if "needs_manual_review = %s" in sql:
        expected = int(params[param_index])
        rows = [row for row in rows if int(row.get("needs_manual_review") or 0) == expected]
        param_index += 1
    if "created_at >= %s" in sql:
        expected = params[param_index]
        rows = [row for row in rows if str(row.get("created_at") or "") >= expected]
        param_index += 1
    if "created_at <= %s" in sql:
        expected = params[param_index]
        rows = [row for row in rows if str(row.get("created_at") or "") <= expected]
    return rows


def _filter_review_summary_rows(storage, compact, params):
    rows = list(storage["review_summary_index"].values())
    value_index = 0
    if "supplier_name like %s" in compact:
        term = str(params[value_index]).strip("%").lower()
        rows = [row for row in rows if term in str(row.get("supplier_name") or "").lower()]
        value_index += 1
    if "upper(credit_code) = %s" in compact:
        term = str(params[value_index]).upper()
        rows = [row for row in rows if str(row.get("credit_code") or "").upper() == term]
        value_index += 1
    for field in ("document_type", "risk_level", "review_status", "needs_manual_review"):
        if f"{field} = %s" not in compact:
            continue
        expected = params[value_index]
        rows = [row for row in rows if row.get(field) == expected]
        value_index += 1
    if "created_at >= %s" in compact:
        expected = str(params[value_index])
        rows = [row for row in rows if str(row.get("created_at") or "") >= expected]
        value_index += 1
    if "created_at <= %s" in compact:
        expected = str(params[value_index])
        rows = [row for row in rows if str(row.get("created_at") or "") <= expected]
    return sorted(rows, key=lambda row: (row.get("created_at") or "", row.get("task_id") or ""), reverse=True)


def _filter_frontend_summary_rows(storage, compact, params):
    if "frontend_status" not in compact and "search_text" not in compact:
        return _filter_review_summary_rows(storage, compact, params)
    where_clause = compact.split(" where ", 1)[1] if " where " in compact else ""
    rows = list(storage["review_summary_index"].values())
    value_index = 0
    if "document_type = %s" in where_clause:
        expected = params[value_index]
        rows = [row for row in rows if row.get("document_type") == expected]
        value_index += 1
    if "frontend_status = 'pending'" in where_clause:
        rows = [row for row in rows if row.get("frontend_status") == "pending"]
    elif "frontend_status = 'confirmed'" in where_clause:
        rows = [row for row in rows if row.get("frontend_status") == "confirmed"]
    elif "frontend_status = 'flagged'" in where_clause:
        rows = [
            row for row in rows
            if row.get("frontend_status") == "flagged" or row.get("risk_level") == "HIGH"
        ]
    if "search_text like %s" in where_clause:
        term = str(params[value_index]).strip("%").lower()
        rows = [row for row in rows if term in str(row.get("search_text") or "").lower()]
    return sorted(rows, key=lambda row: (row.get("created_at") or "", row.get("task_id") or ""), reverse=True)


def _is_today(value):
    from datetime import date

    return str(value or "").startswith(date.today().isoformat())
