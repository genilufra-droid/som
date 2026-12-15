from pathlib import Path
import unittest


class ChatBootFrontendAuditTest(unittest.TestCase):
    """Contract checks for the single-file Chat Boot entry point."""

    @classmethod
    def setUpClass(cls):
        cls.html = Path(__file__).resolve().parents[1].joinpath("soc.html").read_text()

    def test_chat_boot_has_a_visible_entry_and_view(self):
        self.assertIn("{ id:'boot'", self.html)
        self.assertIn("boot:         ['Chat Boot", self.html)
        self.assertIn("boot: () => (window.renderChatBoot", self.html)
        self.assertIn("onclick=\"navigate('boot')\"", self.html)

    def test_note_creates_both_records_and_runs_accountability(self):
        self.assertIn("window.chatBootSend", self.html)
        self.assertIn("source: 'chat_boot'", self.html)
        self.assertIn("chat_boot_task", self.html)
        self.assertIn("chat_boot_inspection", self.html)
        self.assertIn("window.runSupervisor(true)", self.html)
        self.assertIn("notifyCoords('chat_boot'", self.html)

    def test_supervisor_runs_without_opening_the_supervisor_view(self):
        self.assertIn("function runSupervisorBackground(refreshAfter)", self.html)
        self.assertIn("runSupervisorBackground(false);", self.html)
        self.assertIn("document.addEventListener('visibilitychange'", self.html)
        self.assertIn("window.runSupervisorBackground(true)", self.html)

    def test_inspection_only_asks_for_the_missing_equipment(self):
        self.assertIn("chatBootConfirmInspection", self.html)
        self.assertIn("Së pari shto pajisjen te Pajisjet", self.html)
        self.assertIn("Nuk ke nevojë të plotësosh formular", self.html)


if __name__ == "__main__":
    unittest.main()
