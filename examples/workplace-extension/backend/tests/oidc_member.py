"""Sign in one member of a directory group.

This is the only file in the Atlas tests that imports a private Skein module.
Skein has no public helper for this step, so a core release can break it. Keep
each other test on the public contracts.
"""


def sign_in_member(monkeypatch, name: str, groups: tuple[str, ...]) -> None:
    """Accept each bearer token as one person with these directory groups."""
    from app import oidc

    monkeypatch.setattr(oidc, "validate", lambda token: {"token": token})
    monkeypatch.setattr(oidc, "identity", lambda _claims: ("https://idp.test", f"subject:{name}"))
    monkeypatch.setattr(oidc, "principal", lambda _claims: (name, list(groups)))
