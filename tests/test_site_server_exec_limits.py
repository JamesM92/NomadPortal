"""Executable pages are run for strangers, so each run has a time limit and
only a few may run at once. Real scripts, called through the real handlers."""

import os
import threading
import time

import pytest

from nomadnet_web import site_server as ss


@pytest.fixture
def site(tmp_path, monkeypatch):
    monkeypatch.setattr(ss, "PAGE_SCRIPT_TIMEOUT_S", 1.0)
    monkeypatch.setattr(ss, "PAGE_SLOT_WAIT_S", 0.2)
    monkeypatch.setattr(ss, "_WEB_SLOTS", threading.BoundedSemaphore(2))
    monkeypatch.setattr(ss, "_MESH_SLOTS", threading.BoundedSemaphore(2))

    def page(name, body):
        p = tmp_path / name
        p.write_text("#!/bin/sh\n" + body + "\n")
        p.chmod(0o755)

    page("quick.mu", "echo hello")
    page("hang.mu", "sleep 20; echo never")
    page("child.mu", f"(sleep 3; touch {tmp_path}/survived) & wait")
    s = ss.SiteServer(str(tmp_path), str(tmp_path / "files"), str(tmp_path / "id"))
    return s, tmp_path


def web(s, name):
    return s.fetch_page(f"/page/{name}")


def mesh(s, name):
    return s._serve_page(f"/page/{name}", None, None, None, None, None)


def test_a_quick_page_is_unaffected(site):
    s, _ = site
    assert web(s, "quick.mu") == (b"hello\n", None)
    assert mesh(s, "quick.mu") == b"hello\n"


def test_a_hanging_page_is_stopped_for_a_web_visitor(site):
    s, _ = site
    t0 = time.monotonic()
    content, error = web(s, "hang.mu")
    assert time.monotonic() - t0 < 5
    # An error, not content: content would be cached over the last good copy.
    assert content is None and "too long" in error


def test_a_hanging_page_is_stopped_for_a_mesh_visitor(site):
    s, _ = site
    t0 = time.monotonic()
    assert b"too long" in mesh(s, "hang.mu")
    assert time.monotonic() - t0 < 5


def test_processes_the_page_started_are_stopped_too(site):
    s, path = site
    web(s, "child.mu")
    time.sleep(3)
    assert not os.path.exists(path / "survived")


@pytest.mark.parametrize("slots", ["_WEB_SLOTS"])
def test_web_visitors_are_turned_away_when_all_slots_are_taken(site, slots):
    s, _ = site
    sem = getattr(ss, slots)
    sem.acquire(), sem.acquire()
    content, error = web(s, "quick.mu")
    assert content is None and "busy" in error
    sem.release()
    assert web(s, "quick.mu") == (b"hello\n", None)


def test_mesh_has_its_own_slots(site):
    s, _ = site
    ss._MESH_SLOTS.acquire(), ss._MESH_SLOTS.acquire()
    assert b"busy" in mesh(s, "quick.mu")
    assert web(s, "quick.mu") == (b"hello\n", None)


def test_a_slot_is_given_back_after_a_timeout(site):
    s, _ = site
    for _ in range(3):
        web(s, "hang.mu")
    assert web(s, "quick.mu") == (b"hello\n", None)
