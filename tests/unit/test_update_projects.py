"""Tests for scripts/update_essdive_projects.py, which builds the project list."""

import importlib.util
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "update_essdive_projects.py"
_spec = importlib.util.spec_from_file_location("update_essdive_projects", SCRIPT)
update_projects = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(update_projects)


def _mule(project_id, title, sponsor="", project_type="", short_name=""):
    return {
        "url": f"http://mule.ess-dive.lbl.gov/api/v1/project/{project_id}/?format=json",
        "id": project_id,
        "project_title": title,
        "sponsor_program": sponsor,
        "project_type": project_type,
        "short_name": short_name,
    }


def test_registry_names_replace_the_old_login_only_links():
    current = [{
        "name": "Watershed Function",
        "acronym": "WFSFA",
        "aliases": [],
        "mule_id": "a1",
        "sponsor_program_url": "http://mule.ess-dive.lbl.gov/api/v1/sponsor-program/2?format=json",
        "project_type_url": "http://mule.ess-dive.lbl.gov/api/v1/project-types/6?format=json",
    }]

    merged, added, _ = update_projects.merge_projects(current, [
        _mule("a1", "Watershed Function",
              sponsor="Environmental System Science (ESS)", project_type="Lab Award"),
    ])

    assert added == 0
    [project] = merged
    assert project["sponsor_program"] == "Environmental System Science (ESS)"
    assert project["project_type"] == "Lab Award"
    assert "sponsor_program_url" not in project
    assert "project_type_url" not in project


def test_placeholder_values_are_left_out():
    merged, added, _ = update_projects.merge_projects([], [
        _mule("b2", "A New Project", sponsor="N/A", project_type="Unknown"),
        _mule("c3", "Another Project", sponsor="", project_type="Genesis Mission"),
    ])

    assert added == 2
    first, second = merged
    assert "sponsor_program" not in first and "project_type" not in first
    assert "sponsor_program" not in second
    assert second["project_type"] == "Genesis Mission"


def test_the_registry_value_wins_on_every_run():
    current = [{"name": "Old", "aliases": [], "mule_id": "d4", "project_type": "Lab Award"}]

    merged, _, _ = update_projects.merge_projects(current, [
        _mule("d4", "Old", project_type="University Award"),
    ])

    assert merged[0]["project_type"] == "University Award"


def test_projects_missing_from_the_registry_lose_the_old_links_too():
    current = [{
        "name": "Curated Only",
        "aliases": [],
        "project_type_url": "http://mule.ess-dive.lbl.gov/api/v1/project-types/5?format=json",
    }]

    merged, _, _ = update_projects.merge_projects(current, [])

    assert "project_type_url" not in merged[0]
