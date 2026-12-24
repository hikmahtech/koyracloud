"""Per-user project scoping.

koyracloud is single-operator by design: logins in KOYRA_ALLOWED_LOGINS are
admins and see every app, while invited members (the AllowedUser table) are
scoped to only the apps they own. These tests pin that contract so a member
can never see, read, or mutate another user's app.

The shared ``client`` fixture sets KOYRA_DEV_LOGIN, which forces admin and
bypasses this entirely — so these tests use the ``scoped`` fixture, which runs
real cookie-session auth with ``operator`` as the sole admin.
"""


def _mkapp(client, name):
    r = client.post("/api/apps", json={"name": name,
                    "repo_url": "https://github.com/example/app", "branch": "main"})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def test_member_login_is_not_admin(scoped):
    scoped["invite"]("alice")
    me = scoped["as_user"]("alice").get("/api/me").json()
    assert me == {"login": "alice", "is_admin": False}


def test_unlisted_login_is_rejected(scoped):
    # Neither an admin nor an invited member: authenticated cookie, but no access.
    r = scoped["as_user"]("stranger").get("/api/apps")
    assert r.status_code == 403


def test_member_list_shows_only_own_apps(scoped):
    scoped["invite"]("alice")
    scoped["invite"]("bob")
    alice, bob = scoped["as_user"]("alice"), scoped["as_user"]("bob")

    _mkapp(alice, "alice-app")
    _mkapp(bob, "bob-app")

    assert [a["name"] for a in alice.get("/api/apps").json()] == ["alice-app"]
    assert [a["name"] for a in bob.get("/api/apps").json()] == ["bob-app"]

    # The admin sees every app regardless of owner.
    operator = scoped["as_user"]("operator")
    assert {a["name"] for a in operator.get("/api/apps").json()} == {"alice-app", "bob-app"}


def test_member_status_endpoint_is_scoped(scoped):
    scoped["invite"]("alice")
    scoped["invite"]("bob")
    alice, bob = scoped["as_user"]("alice"), scoped["as_user"]("bob")
    alice_id = _mkapp(alice, "alice-app")
    bob_id = _mkapp(bob, "bob-app")

    # /api/apps/status is a dict keyed by app id; a member only sees their own.
    assert set(alice.get("/api/apps/status").json()) == {str(alice_id)}
    assert set(bob.get("/api/apps/status").json()) == {str(bob_id)}
    assert set(scoped["as_user"]("operator").get("/api/apps/status").json()) == \
        {str(alice_id), str(bob_id)}


def test_member_cannot_touch_another_members_app(scoped):
    scoped["invite"]("alice")
    scoped["invite"]("bob")
    alice, bob = scoped["as_user"]("alice"), scoped["as_user"]("bob")
    app_id = _mkapp(alice, "alice-app")

    # Every owner-scoped sub-resource hides the app from a non-owner with 404
    # (not 403 — so existence isn't leaked).
    for path in (f"/api/apps/{app_id}",
                 f"/api/apps/{app_id}/env",
                 f"/api/apps/{app_id}/secrets",
                 f"/api/apps/{app_id}/domains",
                 f"/api/apps/{app_id}/deploys",
                 f"/api/apps/{app_id}/status"):
        assert bob.get(path).status_code == 404, path

    # ...and cannot mutate it either.
    assert bob.put(f"/api/apps/{app_id}/env",
                   json=[{"key": "X", "value": "1"}]).status_code == 404
    assert bob.delete(f"/api/apps/{app_id}").status_code == 404
    assert bob.post(f"/api/apps/{app_id}/deploys", json={}).status_code == 404

    # The owner still has full access; so does the admin.
    assert alice.get(f"/api/apps/{app_id}").status_code == 200
    assert scoped["as_user"]("operator").get(f"/api/apps/{app_id}").status_code == 200


def test_member_cannot_read_another_members_deploy(scoped):
    scoped["invite"]("alice")
    scoped["invite"]("bob")
    alice, bob = scoped["as_user"]("alice"), scoped["as_user"]("bob")
    app_id = _mkapp(alice, "alice-app")
    deploy_id = alice.post(f"/api/apps/{app_id}/deploys", json={}).json()["id"]

    assert bob.get(f"/api/deploys/{deploy_id}").status_code == 404
    assert bob.get(f"/api/deploys/{deploy_id}/log").status_code == 404
    assert alice.get(f"/api/deploys/{deploy_id}").status_code == 200


def test_team_management_is_admin_only(scoped):
    scoped["invite"]("alice")
    alice = scoped["as_user"]("alice")
    operator = scoped["as_user"]("operator")

    # Members can't view or manage the access list.
    assert alice.get("/api/allowed-users").status_code == 403
    assert alice.post("/api/allowed-users", json={"login": "carol"}).status_code == 403

    # The admin can, and sees alice listed as a member (not an admin).
    listing = operator.get("/api/allowed-users").json()
    assert listing["admins"] == ["operator"]
    assert [m["login"] for m in listing["members"]] == ["alice"]


def test_member_of_an_app_sees_and_operates_it_but_cannot_manage_it(scoped):
    scoped["invite"]("alice")
    scoped["invite"]("bob")
    alice, bob = scoped["as_user"]("alice"), scoped["as_user"]("bob")
    app_id = _mkapp(alice, "alice-app")
    assert bob.get(f"/api/apps/{app_id}").status_code == 404

    # Owner adds bob (case-insensitive, stored lowercase).
    assert alice.put(f"/api/apps/{app_id}/members", json={"login": "Bob"}).status_code == 204
    assert alice.get(f"/api/apps/{app_id}/members").json() == \
        {"owner_login": "alice", "members": ["bob"]}

    # bob now sees it everywhere an owner would, and can operate it.
    assert [a["name"] for a in bob.get("/api/apps").json()] == ["alice-app"]
    assert set(bob.get("/api/apps/status").json()) == {str(app_id)}
    assert bob.get(f"/api/apps/{app_id}").json()["owner_login"] == "alice"
    assert bob.put(f"/api/apps/{app_id}/env",
                   json=[{"key": "X", "value": "1"}]).status_code == 200
    deploy_id = bob.post(f"/api/apps/{app_id}/deploys", json={}).json()["id"]
    assert bob.get(f"/api/deploys/{deploy_id}/log").status_code == 200

    # ...but cannot delete it or change who is on it.
    assert bob.delete(f"/api/apps/{app_id}").status_code == 403
    assert bob.put(f"/api/apps/{app_id}/members", json={"login": "carol"}).status_code == 403
    assert bob.delete(f"/api/apps/{app_id}/members/bob").status_code == 403

    # Removed by the owner: hidden again (404, not 403).
    assert alice.delete(f"/api/apps/{app_id}/members/bob").status_code == 204
    assert bob.get(f"/api/apps/{app_id}").status_code == 404
    assert bob.get("/api/apps").json() == []


def test_only_the_owner_can_change_the_repo_url(scoped):
    """Repointing an app at another repo puts different code on a live service,
    so it sits with delete and membership on the owner's side of the line —
    a member may still edit the branch and the toggles."""
    scoped["invite"]("alice")
    scoped["invite"]("bob")
    alice, bob = scoped["as_user"]("alice"), scoped["as_user"]("bob")
    app_id = _mkapp(alice, "alice-app")
    assert alice.put(f"/api/apps/{app_id}/members", json={"login": "bob"}).status_code == 204

    # A member may still save the rest of the settings form.
    assert bob.patch(f"/api/apps/{app_id}",
                     json={"branch": "dev", "auto_deploy": True}).status_code == 200
    # Re-sending the current URL is not a change, so the form still saves.
    assert bob.patch(f"/api/apps/{app_id}",
                     json={"repo_url": "https://github.com/example/app",
                           "branch": "dev"}).status_code == 200
    # Changing it is refused, and nothing is written.
    r = bob.patch(f"/api/apps/{app_id}", json={"repo_url": "https://github.com/example/other"})
    assert r.status_code == 403
    assert alice.get(f"/api/apps/{app_id}").json()["repo_url"] == "https://github.com/example/app"

    # The owner can, and so can an admin.
    assert alice.patch(f"/api/apps/{app_id}",
                       json={"repo_url": "https://github.com/example/other"}).status_code == 200
    assert scoped["as_user"]("operator").patch(
        f"/api/apps/{app_id}", json={"repo_url": "https://github.com/example/third"}
    ).status_code == 200


def test_admin_can_add_members_to_any_app(scoped):
    scoped["invite"]("alice")
    scoped["invite"]("bob")
    app_id = _mkapp(scoped["as_user"]("alice"), "alice-app")
    operator = scoped["as_user"]("operator")
    assert operator.put(f"/api/apps/{app_id}/members", json={"login": "bob"}).status_code == 204
    assert operator.put(f"/api/apps/{app_id}/members", json={"login": "bob"}).status_code == 204  # idempotent
    assert operator.put(f"/api/apps/{app_id}/members", json={"login": "alice"}).status_code == 204  # owner: no-op
    assert operator.get(f"/api/apps/{app_id}/members").json()["members"] == ["bob"]
    assert scoped["as_user"]("bob").get(f"/api/apps/{app_id}").status_code == 200
    assert operator.put(f"/api/apps/{app_id}/members", json={"login": "not a login!"}).status_code == 422


def test_admin_hands_an_app_to_another_user(scoped):
    """#80. The new owner is matched whatever the case of their GitHub login."""
    scoped["invite"]("alice")
    scoped["invite"]("bob")
    alice, bob, operator = (scoped["as_user"](n) for n in ("alice", "Bob", "operator"))
    app_id = _mkapp(alice, "alice-app")
    url = f"/api/apps/{app_id}/owner"
    assert alice.put(f"/api/apps/{app_id}/members", json={"login": "bob"}).status_code == 204

    assert alice.put(url, json={"login": "bob"}).status_code == 403       # admins only
    r = operator.put(url, json={"login": "carol"})                        # cannot sign in
    assert r.status_code == 422 and "Invite them" in r.json()["detail"]
    assert operator.put("/api/apps/999/owner", json={"login": "bob"}).status_code == 404

    assert operator.put(url, json={"login": "BOB"}).status_code == 200
    # bob is the owner, no longer a member as well, and can manage the app.
    listing = bob.get(f"/api/apps/{app_id}/members").json()
    assert listing["owner_login"].lower() == "bob" and listing["members"] == []
    assert [a["name"] for a in bob.get("/api/apps").json()] == ["alice-app"]
    assert bob.get(f"/api/apps/{app_id}/notify").json()["owner_login"].lower() == "bob"
    assert bob.put(f"/api/apps/{app_id}/members", json={"login": "dave"}).status_code == 204
    # alice is out.
    assert alice.get(f"/api/apps/{app_id}").status_code == 404
    assert alice.get("/api/apps").json() == []
