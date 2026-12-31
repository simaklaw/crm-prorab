"""Security regression tests for the isolated Section 6 D3 sandbox."""
import unittest

from tests.section6_d3_sandbox import (
    AccessDenied, JournalState, ResourceKind, SandboxAccessPolicy, Scope,
)


class Section6D3SandboxTests(unittest.TestCase):
    def setUp(self):
        self.scope = Scope(1, 10, 100)
        self.journal = JournalState(self.scope)
        self.policy = SandboxAccessPolicy()

    def test_default_deny_including_owner_like_user_id(self):
        for user_id in (1, 7, 99):
            with self.subTest(user_id=user_id), self.assertRaises(AccessDenied):
                self.policy.require(
                    user_id=user_id, requested_scope=self.scope,
                    journal=self.journal, resource=ResourceKind.METADATA,
                )

    def test_explicit_exact_scope_grant_allows_metadata(self):
        self.policy.grant(actor_id=1, user_id=7, scope=self.scope)
        self.policy.require(
            user_id=7, requested_scope=self.scope,
            journal=self.journal, resource=ResourceKind.METADATA,
        )

    def test_metadata_grant_does_not_allow_original_download(self):
        self.policy.grant(actor_id=1, user_id=7, scope=self.scope, metadata=True, original=False)
        with self.assertRaises(AccessDenied):
            self.policy.require(
                user_id=7, requested_scope=self.scope,
                journal=self.journal, resource=ResourceKind.ORIGINAL,
            )

    def test_original_requires_explicit_permission(self):
        self.policy.grant(actor_id=1, user_id=7, scope=self.scope, original=True)
        self.policy.require(
            user_id=7, requested_scope=self.scope,
            journal=self.journal, resource=ResourceKind.ORIGINAL,
        )

    def test_company_project_and_journal_scope_are_exact(self):
        self.policy.grant(actor_id=1, user_id=7, scope=self.scope, original=True)
        for other in (Scope(2, 10, 100), Scope(1, 11, 100), Scope(1, 10, 101)):
            with self.subTest(scope=other), self.assertRaises(AccessDenied):
                self.policy.require(
                    user_id=7, requested_scope=other,
                    journal=JournalState(other), resource=ResourceKind.METADATA,
                )

    def test_journal_must_be_active_and_project_not_archived(self):
        self.policy.grant(actor_id=1, user_id=7, scope=self.scope)
        for state in (
            JournalState(self.scope, active=False),
            JournalState(self.scope, project_archived=True),
        ):
            with self.subTest(state=state), self.assertRaises(AccessDenied):
                self.policy.require(
                    user_id=7, requested_scope=self.scope,
                    journal=state, resource=ResourceKind.METADATA,
                )

    def test_revoke_takes_effect_immediately(self):
        self.policy.grant(actor_id=1, user_id=7, scope=self.scope, original=True)
        self.policy.revoke(actor_id=1, user_id=7, scope=self.scope)
        with self.assertRaises(AccessDenied):
            self.policy.require(
                user_id=7, requested_scope=self.scope,
                journal=self.journal, resource=ResourceKind.ORIGINAL,
            )

    def test_audit_is_append_only_view_and_records_grant_revoke_read(self):
        self.policy.grant(actor_id=1, user_id=7, scope=self.scope)
        self.policy.require(
            user_id=7, requested_scope=self.scope,
            journal=self.journal, resource=ResourceKind.METADATA,
        )
        self.policy.revoke(actor_id=1, user_id=7, scope=self.scope)
        events = self.policy.audit_events
        self.assertEqual([event.action for event in events], ["grant", "read", "revoke"])
        self.assertIsInstance(events, tuple)

    def test_invalid_or_empty_grant_is_rejected(self):
        with self.assertRaises(ValueError):
            self.policy.grant(actor_id=0, user_id=7, scope=self.scope)
        with self.assertRaises(ValueError):
            self.policy.grant(
                actor_id=1, user_id=7, scope=self.scope,
                metadata=False, original=False,
            )


if __name__ == "__main__":
    unittest.main()
