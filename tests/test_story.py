"""The story page has to tell the truth, because it is the first thing people see."""

from __future__ import annotations

import pytest

from app import story

RUPEES_1000 = 100_000


@pytest.fixture(scope="module")
def scenes():
    return story.tell()


def test_this_app_pays_once_through_the_crash_and_the_double_click(scenes):
    assert [scene.left_account_paise for scene in scenes] == [
        RUPEES_1000, RUPEES_1000, 0, RUPEES_1000, 2 * RUPEES_1000, 2 * RUPEES_1000,
    ]


def test_the_simple_app_pays_again(scenes):
    assert [scene.simple_left_account_paise for scene in scenes] == [
        RUPEES_1000, 2 * RUPEES_1000, 0, 2 * RUPEES_1000, 3 * RUPEES_1000, 3 * RUPEES_1000,
    ]


def test_the_record_only_counts_what_is_certain(scenes):
    assert [scene.recorded_paise for scene in scenes] == [
        0, RUPEES_1000, 0, RUPEES_1000, 0, 2 * RUPEES_1000,
    ]
    assert dict(scenes[4].refunds) == {"R1": "review", "R2": "review"}
    assert scenes[5].paid_twice_paise == RUPEES_1000


def test_the_page_shows_one_more_scene_at_a_time(client):
    first = client.get("/story").text
    assert "Scene 1 of 6" in first
    assert "The power goes out" in first and "Both apps start again" not in first
    assert 'href="/story?scene=2#now"' in first

    last = client.get("/story?scene=6").text
    assert "A person closes the case" in last
    assert "To get back: ₹1000.00" in last
    assert "Next scene" not in last


@pytest.mark.parametrize("scene", ["0", "-3", "99", "abc", ""])
def test_a_strange_scene_number_still_shows_the_story(client, scene):
    answer = client.get("/story", params={"scene": scene})
    assert answer.status_code == 200
    assert "The power goes out" in answer.text


def test_opening_the_story_saves_nothing_in_the_real_database(client):
    store = client.app.state.integration.store
    client.get("/story?scene=6")
    with store.db.read() as conn:
        assert conn.execute("SELECT COUNT(*) AS n FROM runs").fetchone()["n"] == 0
