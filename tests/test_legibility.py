"""Phase 1 — legibility: the divergence marker (#163-A, C3).

Capabilities are now fluid — seeded by the role's full template at spawn, widened by a
grant — while the ROLE label is frozen at spawn. That is a readable design only if the drift between the two is
VISIBLE, and these pin the device that makes it so (§2.5): the **`sb status` ROLE column**
carries a SIGNED marker — widened and narrowed are different news, and one undirected mark
would collapse them into an unreadable bit.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from switchboard import board, status as status_mod, store  # noqa: E402
from switchboard.broker import (  # noqa: E402
    CAP_DISPATCH, CAP_FORK, Broker,
)

from test_grants import Fixture  # noqa: E402


class Legibility(Fixture):
    """#326 CHANGED WHAT DIVERGENCE IS, and these tests with it. Every role now resolves to
    the whole shipped vocabulary, so granting a shipped capability adds nothing to anybody
    and cannot draw a mark. What still can, and what the marks are now tested through, is a
    capability this REPO mints on a role of its own — the open-ended half of the vocabulary,
    which #326 deliberately left alone.

    The other half is gone by construction: a live set is read as the stored rows UNIONED
    with the role's template (`Broker._held_of`, `status._capability_sets`), so it is never
    NARROWER than the template and the `−` sign has nothing to fire on. That union is the
    migration for a running fleet, and `test_a_row_short_of_its_template_draws_no_mark`
    pins the rendering half of it."""

    MINTED = ("deploy", "release-train", "publish-artifacts")

    def setUp(self):
        super().setUp()
        (self.repo / ".switchboard").mkdir(exist_ok=True)
        (self.repo / ".switchboard" / "roles.toml").write_text(
            "[deployer]\ncapabilities = [" +
            ", ".join(f'"{c}"' for c in self.MINTED) + "]\n")
        self.b = Broker(self.db, self.h, repo=self.repo)   # roles.toml is read on build

    def snap(self):
        """The readout as `sb status` computes it: this repo's roles, no herdr."""
        return status_mod.collect(self.db, None, repo=self.repo)

    def cell(self, name: str) -> str:
        return {a.name: a.role_cell for a in self.snap().agents}[name]


# ---------------------------------------------------------------------------
# The `sb status` ROLE column
# ---------------------------------------------------------------------------


class DivergenceMarkerTest(Legibility, unittest.TestCase):

    def test_caps_equal_to_the_template_draw_the_plain_role_name(self):
        """The absence of a marker IS the signal — a label with no mark must be
        trustworthy, or every row has to be checked by hand. Since #326 that
        is every ordinary row in a fleet, which makes it worth more rather than less."""
        top = self.top()
        lead = self.spawn(top, "worker", "l")
        reviewer = self.spawn(lead, "reviewer", "rv")
        self.assertEqual(self.cell(top), "dispatcher")
        self.assertEqual(self.cell(lead), "worker")
        self.assertEqual(self.cell(reviewer), "reviewer")

    def test_a_widened_row_is_marked_with_what_it_gained(self):
        """Objective 7: a granted reviewer is MORE powerful than its label says, and the
        column says which capability made it so.

        The grant is a capability this REPO minted, because since #326 every shipped one is
        already in every template and granting it would be news about nothing."""
        top = self.top()
        lead = self.spawn(top, "deployer", "l")        # the role this repo minted them on
        reviewer = self.spawn(lead, "reviewer", "rv")
        self.b.grant(reviewer, "deploy", me=lead)
        self.assertEqual(self.cell(reviewer), "reviewer +deploy")

    def test_a_row_short_of_its_template_draws_no_mark(self):
        """Objective 8's other half, and #326 turned it around. A row seeded under an older,
        narrower template is the ordinary shape of a RUNNING fleet on the day this ships,
        and its live set is read as the stored rows unioned with the template it has now
        (`Broker._held_of`) — so it is not crippled and must not be drawn as though it were.
        The `−` rendering stays in `role_cell` for a repo that re-arms role restrictions;
        nothing in a soft-roles fleet reaches it."""
        top = self.top()
        legacy = self.spawn(top, "worker", "old")
        self.db.execute("DELETE FROM capabilities WHERE agent=? AND cap IN (?,?)",
                        (legacy, CAP_DISPATCH, CAP_FORK))     # seeded before #326
        self.db.commit()
        self.assertNotIn(CAP_DISPATCH, store.held_capabilities(self.db, legacy))
        self.assertEqual(self.cell(legacy), "worker")
        self.b.require_capability(legacy, CAP_DISPATCH)       # and the gate agrees

    def test_a_delegable_only_cap_is_drawn_distinctly_from_a_held_one(self):
        """"May pass this to its children" must never read as "does this itself" — the
        researcher below still fails the gate on the very capability its row names."""
        top = self.top()
        lead = self.spawn(top, "deployer", "l")
        researcher = self.spawn(lead, "researcher", "r")
        self.b.grant(researcher, "deploy", delegable=True, me=lead)
        self.assertEqual(self.cell(researcher), "researcher →deploy")
        with self.assertRaises(ValueError):
            self.b.require_capability(researcher, "deploy")

        # And the held form of the same capability on the same role reads differently.
        other = self.spawn(lead, "researcher", "r2")
        self.b.grant(other, "deploy", me=lead)
        self.assertEqual(self.cell(other), "researcher +deploy")

    def test_a_lead_row_carries_the_mark_when_a_descendant_diverges(self):
        """Objective 12. At 20+ sibling rows, finding the one granted child by reading
        every leaf is not a glance — so the ancestors say "look below me", and say it
        without claiming the divergence is their own."""
        top = self.top()
        lead = self.spawn(top, "deployer", "l")
        worker = self.spawn(lead, "worker", "w")
        quiet = self.spawn(lead, "worker", "w2")
        self.assertEqual(self.cell(lead), "deployer")         # nothing below it yet
        self.b.grant(worker, "deploy", me=lead)               # a capability this repo minted

        self.assertEqual(self.cell(worker), "worker +deploy")
        self.assertEqual(self.cell(lead), "deployer ↓")  # aggregated, not its own
        self.assertEqual(self.cell(top), "dispatcher ↓")  # all the way up
        self.assertEqual(self.cell(quiet), "worker")          # and never sideways

    def test_the_column_is_sized_to_the_marker_and_nothing_is_clipped(self):
        """The ROLE column has no clip, so the marker widens it rather than being cut off
        — the property §2.5 chose `sb status` over a board glyph for."""
        top = self.top()
        lead = self.spawn(top, "deployer", "l")
        reviewer = self.spawn(lead, "reviewer", "rv")
        self.b.grant(reviewer, "deploy", me=lead)
        text = status_mod.render(self.snap())
        self.assertIn("reviewer +deploy", text)

    def test_the_names_are_dropped_for_a_bare_sign_before_the_line_wraps(self):
        """A heavily granted row must not push every other column off a terminal. The
        SIGN is what survives, exactly as `richboard.marker_short` keeps the word.

        The three capabilities are this repo's own minted ones since #326: no shipped
        capability diverges from any template any more, so a row can only be overloaded by
        the open-ended half of the vocabulary."""
        top = self.top()
        lead = self.spawn(top, "deployer", "l")
        agent = self.spawn(lead, "reviewer", "q")
        for cap in self.MINTED:
            self.b.grant(agent, cap, me=lead)
        self.assertEqual(self.cell(agent), "reviewer+")

    def test_a_row_older_than_the_substrate_draws_no_marker(self):
        """A NULL seed is a row nobody seeded, not a row seeded with nothing: its set is
        DERIVED at the gate, so there is nothing to diverge and a marker on it would be
        the substrate inventing news about a row that predates it."""
        top = self.top()
        lead = self.spawn(top, "worker", "l")
        self.db.execute("UPDATE agents SET seed_capabilities=NULL WHERE name=?", (lead,))
        self.db.execute("DELETE FROM capabilities WHERE agent=?", (lead,))
        self.db.commit()
        self.assertEqual(self.cell(lead), "worker")

    def test_nothing_competes_for_the_boards_one_trouble_slot(self):
        """Objective 11: `board.marker` stays BLOCKED/GONE/STALLED only. A rights change
        is news to read, not a row a human has to act on this second."""
        top = self.top()
        lead = self.spawn(top, "deployer", "l")
        worker = self.spawn(lead, "worker", "w")
        self.b.grant(worker, "deploy", me=lead)               # a capability this repo minted
        rows = {a.name: a for a in self.snap().agents}
        self.assertEqual(board.marker(rows[worker]), "")
        self.assertEqual(board.marker(rows[lead]), "")
