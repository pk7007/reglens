"""C3 storage: migration 4, stored suggestions, human corrections with history, CLI.

Documents and versions are SYNTHETIC fixtures.
"""

from datetime import date

import pytest

from reglens import cli, versions
from reglens.config import Settings
from reglens.db import repository as repo
from reglens.errors import StorageError
from reglens.models import AmendmentRef, Paragraph, SourceDoc

V1, V2 = date(2024, 1, 1), date(2025, 6, 1)
DOC = SourceDoc(
    doc_id="SYN",
    title="Synthetic Directions",
    url="https://rbi.org.in/x",
    format="html",
    issue_date=date(2020, 1, 1),
    last_amended=V2,
)


def _p(pid: str, text: str, seq: int, vd: date, eff: date | None = None) -> Paragraph:
    refs = (
        [
            AmendmentRef(
                footnote_id="f", action="substituted", effective_date=eff, text="synthetic footnote"
            )
        ]
        if eff
        else []
    )
    return Paragraph(
        doc_id="SYN",
        para_id=pid,
        seq=seq,
        heading_path=["Ch"],
        text=text,
        source_url="https://rbi.org.in/x",
        version_date=vd,
        amendment_refs=refs,
    )


OLD = [
    _p("1", "Records shall be preserved for at least five years.", 0, V1),
    _p("2", "The bank may obtain a declaration from the customer.", 1, V1),
    _p("3", "Old provision to be removed entirely from the text.", 2, V1),
]
NEW = [
    _p("1", "Records shall be preserved for at least ten years.", 0, V2, eff=date(2025, 7, 1)),
    _p("2", "The bank shall obtain a declaration from the customer.", 1, V2),
    _p("4", "A brand new synthetic requirement about cyber incidents.", 2, V2),
]


@pytest.fixture
def env(tmp_path):
    s = Settings(_env_file=None, data_dir=tmp_path)
    conn = repo.connect(s.db_path)
    repo.migrate(conn)
    versions.register_version(conn, s, DOC, OLD, version_date=V1, content_sha256="a" * 64)
    versions.register_version(conn, s, DOC, NEW, version_date=V2, content_sha256="b" * 64)
    yield s, conn
    conn.close()


def test_migration_4_keeps_existing_change_rows() -> None:
    conn = repo.connect(":memory:")
    repo.migrate(conn, target=3)
    conn.execute(
        "INSERT INTO documents VALUES ('SYN','t','u','html','2020-01-01','2020-01-01',"
        "NULL,'2020-01-01T00:00:00+00:00',NULL,NULL)"
    )
    conn.execute(
        "INSERT INTO document_versions (doc_id, version_date, content_sha256, is_current)"
        " VALUES ('SYN','2020-01-01', ?, 1)",
        ("a" * 64,),
    )
    conn.execute(
        "INSERT INTO change_records (doc_id, from_version_id, to_version_id, old_para_id,"
        " new_para_id, change_type, summary) VALUES ('SYN',1,1,'1','1','modified','x')"
    )
    conn.commit()
    assert repo.migrate(conn, target=4) == 1  # exactly migration 4
    (row,) = repo.list_change_records(conn, "SYN")
    assert row.change_type == "modified" and row.method == "rules" and row.evidence == []


def test_change_report_save_and_correct(env) -> None:
    s, conn = env
    v_old, v_new, sug = versions.change_report(conn, s, "SYN", V1, V2)
    by_new = {x.new_ids: x for x in sug}
    assert by_new[("1",)].change_type == "tightened"
    assert by_new[("1",)].effective_date == date(2025, 7, 1)  # from the footnote
    assert by_new[("2",)].change_type == "tightened"  # may -> shall
    kinds = {x.change_type for x in sug}
    assert {"added", "removed"} <= kinds
    assert versions.save_changes(conn, "SYN", v_old, v_new, sug) == len(sug)
    assert versions.save_changes(conn, "SYN", v_old, v_new, sug) == 0  # stored once
    first = repo.list_change_records(conn, "SYN")[0]
    e1 = repo.correct_change(conn, first.change_id, "relaxed", "reviewer-a", "checked")
    e2 = repo.correct_change(conn, first.change_id, "modified", "reviewer-b")
    assert (e1.previous_label, e2.previous_label) == (None, "relaxed")
    after = repo.list_change_records(conn, "SYN")[0]
    assert after.human_label == "modified" and after.change_type == first.change_type
    hist = repo.list_label_history(conn, first.change_id)
    assert [(h.new_label, h.reviewer) for h in hist] == [
        ("relaxed", "reviewer-a"),
        ("modified", "reviewer-b"),
    ]
    with pytest.raises(StorageError):
        repo.correct_change(conn, 9999, "added", "r")
    with pytest.raises(ValueError):
        repo.correct_change(conn, first.change_id, "made_up", "r")


def test_save_changes_is_all_or_nothing(env) -> None:
    from reglens.db.records import ChangeRecordRow

    s, conn = env
    v_old, v_new, _ = versions.change_report(conn, s, "SYN", V1, V2)
    good = ChangeRecordRow(
        doc_id="SYN",
        from_version_id=v_old.version_id,
        to_version_id=v_new.version_id,
        old_para_id="1",
        new_para_id="1",
        change_type="modified",
        summary="x",
        effective_date=None,
        evidence_old=None,
        evidence_new=None,
    )
    # bypass model validation so the second row fails the database CHECK constraint
    bad = good.model_copy(update={"change_type": "not_a_type"})
    with pytest.raises(StorageError):
        repo.insert_change_records(conn, [good, bad])
    assert repo.list_change_records(conn, "SYN") == []  # the good row was rolled back too


def test_cli_classified_diff_and_labels(env, monkeypatch, capsys) -> None:
    s, _ = env
    monkeypatch.setattr(cli, "get_settings", lambda: s)
    assert (
        cli.main(["diff", "--doc", "SYN", "--old", "2024-01-01", "--new", "2025-12-31", "--save"])
        == 0
    )
    out = capsys.readouterr().out
    assert "tightened" in out and "not a probability" in out and "effective 2025-07-01" in out
    assert cli.main(["changes", "list", "--doc", "SYN"]) == 0
    listed = capsys.readouterr().out
    cid = int(listed.split()[0].lstrip("#"))
    assert (
        cli.main(["changes", "label", "--id", str(cid), "--type", "relaxed", "--reviewer", "me"])
        == 0
    )
    assert cli.main(["changes", "history", "--id", str(cid)]) == 0
    assert "None -> relaxed by me" in capsys.readouterr().out
    assert cli.main(["changes", "label", "--id", str(cid), "--type", "relaxed"]) == 2


def test_changes_eval_needs_labels_then_scores(env, tmp_path, monkeypatch, caplog) -> None:
    import json

    from reglens import eval_run

    s, _ = env
    labels = tmp_path / "changes.jsonl"
    labels.write_text("", encoding="utf-8")
    monkeypatch.setattr(eval_run, "CHANGES_FILE", labels)
    monkeypatch.setattr(eval_run, "EVAL_DIR", tmp_path)
    monkeypatch.setattr(cli, "get_settings", lambda: s)
    assert cli.main(["eval", "--stage", "changes"]) == 2
    assert "no labels yet" in caplog.text
    rows = [  # synthetic gold labels for the synthetic versions above
        {
            "pair_id": "S1",
            "doc_id": "SYN",
            "old_version": "2024-01-01",
            "new_version": "2025-06-01",
            "old_para_id": "1",
            "new_para_id": "1",
            "change_type": "tightened",
        },
        {
            "pair_id": "S2",
            "doc_id": "SYN",
            "old_version": "2024-01-01",
            "new_version": "2025-06-01",
            "old_para_id": None,
            "new_para_id": "4",
            "change_type": "added",
        },
        {
            "pair_id": "S3",
            "doc_id": "SYN",
            "old_version": "2024-01-01",
            "new_version": "2025-06-01",
            "old_para_id": "2",
            "new_para_id": "2",
            "change_type": "relaxed",
        },
    ]
    labels.write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")
    report = eval_run.changes_eval(s)
    assert report["labels"] == 3 and report["aligned"] == 3
    assert report["misses"] == [{"pair_id": "S3", "label": "relaxed", "predicted": "tightened"}]
    text = (tmp_path / "changes_report.md").read_text(encoding="utf-8")
    assert "| added | 1 | 0 | 0 | 1 | 1 | 1 |" in text and "S3: labelled relaxed" in text
