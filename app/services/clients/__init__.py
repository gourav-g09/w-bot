"""Backend HTTP clients for the KYC (user-service) and loan (tc-lms) journeys.

Each backend has an abstract interface, a real httpx implementation, and an
in-process fake. The journey depends only on the interfaces, so the app boots
and tests run with fakes when ``backends_enabled`` is False (see
:mod:`app.core.config`).
"""
