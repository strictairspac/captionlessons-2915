from app.access import Actor
from app.domain.contracts import RECORDS
from app.errors import BusinessError
from tests.support import CatalogCase

QUERY = {"text": "促读", "day": 50, "available_minutes": 20}
ROLL = {"text": "促读", "day": 50, "available_minutes": 120}


def learner(index):
    return Actor(f"learner-{index:02d}", "viewer")


class RouteFeedbackTests(CatalogCase):
    def setUp(self):
        super().setUp()
        self.generation = self.seed()
        self.coach = Actor("coach", "publisher")

    def expose(self, actor, query=ROLL):
        return self.catalog.search(actor, query, observe=True)

    def reply(self, actor, impression, lesson, event):
        return self.catalog.add_feedback(actor, {
            "impression_id": impression["impression_id"], "item_id": lesson, "event": event})

    def route(self, actor, query=QUERY):
        return self.catalog.search(actor, query)

    def test_repeated_completion_does_not_reorder(self):
        # Learner A opens the speaker lesson nine times, then completes it.
        opens = [self.expose(learner(1)) for _ in range(9)]
        for exposed in opens:
            self.reply(learner(1), exposed, "CP-SPOT-1", "opened")
        self.reply(learner(1), opens[0], "CP-SPOT-1", "completed")
        after_first = [item["id"] for item in self.route(learner(50))["items"]]
        self.assertEqual(self.route(learner(1))["completed_learners"]["CP-SPOT-1"], 1)
        for exposed in opens[1:]:
            self.reply(learner(1), exposed, "CP-SPOT-1", "completed")
        after_repeats = [item["id"] for item in self.route(learner(50))["items"]]
        self.assertEqual(after_first, after_repeats)
        self.assertEqual(self.route(learner(50))["completed_learners"]["CP-SPOT-1"], 1)

    def test_each_learner_counts_once_per_lesson(self):
        exposed = {index: self.expose(learner(index)) for index in range(1, 13)}
        # Eleven others each view the speaker lesson once; two complete sound.
        for index in range(2, 13):
            self.reply(learner(index), exposed[index], "CP-SPOT-1", "opened")
        self.reply(learner(2), exposed[2], "CP-SOUND-1", "completed")
        self.reply(learner(3), exposed[3], "CP-SOUND-1", "completed")
        # Learner A opened the speaker lesson behind the scenes; they complete it
        # once, and further retries of that same completion do not add weight.
        self.reply(learner(1), exposed[1], "CP-SPOT-1", "completed")
        for _ in range(8):
            self.reply(learner(1), exposed[1], "CP-SPOT-1", "completed")
        counts = self.route(learner(60), ROLL)["completed_learners"]
        self.assertEqual(counts["CP-SPOT-1"], 1)
        self.assertEqual(counts["CP-SOUND-1"], 2)

    def test_old_revision_completion_stays_with_old_cut(self):
        old_revision = next(row["revision"] for row in RECORDS if row["id"] == "CP-SPOT-1")
        held = [self.expose(learner(index)) for index in (1, 2)]
        for exposed in held:
            self.assertEqual(next(item["revision"] for item in exposed["items"]
                                  if item["id"] == "CP-SPOT-1"), old_revision)
        # Ten minutes later the course revision is live, then the stalled
        # receipts for the old cut arrive.
        changed = [dict(row, revision=old_revision + 1) if row["id"] == "CP-SPOT-1" else row
                   for row in RECORDS]
        self.edit("ingest", {"events": [{"id": row["id"], "sequence": 2, "record": row}
                                        for row in changed]}, "revision-bump")
        published = self.edit("publish", {"revision": 1, "expected_generation": self.generation},
                              "revision-publish")
        self.assertGreater(published["generation"], self.generation)
        for index, exposed in zip((1, 2), held):
            self.reply(learner(index), exposed, "CP-SPOT-1", "completed")
        result = self.route(learner(60), ROLL)
        self.assertEqual(result["completed_learners"]["CP-SPOT-1"], 0)
        lesson = next(item for item in result["items"] if item["id"] == "CP-SPOT-1")
        self.assertEqual(lesson["revision"], old_revision + 1)

    def test_replaying_the_same_board_keeps_the_order(self):
        exposed = [self.expose(learner(index)) for index in (1, 2, 3)]
        for actor, view in zip((learner(1), learner(2), learner(3)), exposed):
            self.reply(actor, view, "CP-SPOT-1", "completed")
        before = [item["id"] for item in self.route(learner(40), ROLL)["items"]]
        for actor, view in zip((learner(1), learner(2), learner(3)), exposed):
            self.reply(actor, view, "CP-SPOT-1", "completed")
        after = [item["id"] for item in self.route(learner(40), ROLL)["items"]]
        self.assertEqual(before, after)
        self.assertEqual(self.route(learner(40), ROLL)["completed_learners"]["CP-SPOT-1"], 3)

    def test_voiding_misbound_receipt_recomputes_route_at_once(self):
        name = learner(1).name
        evidence = {"evidence": "E-300", "source": "CHECK-300", "learner": name, "lesson": "CP-SPOT-1",
                    "lesson_revision": 3, "asset": "语速片·河岸", "rubric_revision": "QC-2", "day": 50,
                    "checks": 24, "errors": 1}
        submission = {"command": "assess_clip", "expected_generation": self.generation, "payload": evidence}
        granted = self.edit("operate", submission, "assess-once")
        self.assertEqual(granted["response"]["learner"], name)
        # Retries read back the recorded answer, and never add a second score.
        self.assertEqual(self.edit("operate", submission, "assess-once"), granted)
        self.assertEqual(self.route(learner(1))["progression"]["speaker"]["count"], 1)
        # A distinct submission of the same fact cannot be scored twice either.
        with self.assertRaisesRegex(BusinessError, "已使用"):
            self.catalog.edit(self.coach, "operate",
                              dict(submission, expected_generation=granted["generation"]), "assess-twice")
        notice = {"command": "void_evidence", "expected_generation": granted["generation"],
                  "payload": {"evidence": "E-300", "source": "CHECK-300", "reason": "错绑片名"}}
        voided = self.edit("operate", notice, "void-300")
        self.assertEqual(voided["response"]["status"], "voided")
        route = self.route(learner(1))
        self.assertEqual(route["items"][0]["id"], "CP-SPOT-1")
        self.assertEqual(route["progression"]["speaker"]["count"], 0)
