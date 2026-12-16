"""Keep new automatic work in the shared visibility contract."""
import re
import unittest
from pathlib import Path

APP = Path(__file__).resolve().parents[1] / 'app'


class ScreenSchedulingTest(unittest.TestCase):
    def test_new_schedulers_need_a_lifecycle_owner(self):
        # One-shot actions with no recurring work. New nodes should schedule
        # with NeoLiveUpdates, or use NeoPageActions for delayed form work.
        one_shots = {
            'frost_models.js', 'frost_predictions.js', 'mobile_drawer.js',
            'neorain_delay_info.js', 'neoscorpion_admin_forms.js',
            'neostaffing_employee_editor.js', 'neostaffing_employee_recovery.js',
            'neostaffing_org_context.js', 'neostaffing_org_layout.js',
            'neostaffing_scope_rail.js', 'neostaffing_shift_map.js',
            'neostaffing_timecard_archive.js', 'neosubzero_evidence.js',
            'operational_shell.js', 'staffing_people.js', '_board_layout_shared.html',
            '_delay_panel_shared.html', 'neonodes/neorain/outbound.html',
        }
        new_owners = []
        for path in APP.rglob('*'):
            if path.suffix not in ('.js', '.html') or 'vendor' in path.parts:
                continue
            text = path.read_text(encoding='utf-8')
            if not re.search(r'\b(?:setTimeout|setInterval|requestAnimationFrame|requestIdleCallback|EventSource|WebSocket)\s*\(', text):
                continue
            if path.name == 'neoscorpion_fuel_status.js':
                self.assertIn('window.clearInterval(timer)', text)
                self.assertIn('NeoLiveUpdates?.watch', text)
            else:
                self.assertNotRegex(text, r'\b(?:setInterval|WebSocket|EventSource)\s*\(', str(path))
            if any(word in text for word in ('NeoLiveUpdates', 'NeoPageActions')):
                continue
            if not any(path.as_posix().endswith('/' + name) for name in one_shots):
                new_owners.append(path.relative_to(APP).as_posix())
        self.assertEqual(new_owners, [], 'Review scheduling against docs/visible-screens.md')

    def test_no_unattended_worker_fetches(self):
        worker = (APP / 'static/service-worker.js').read_text(encoding='utf-8')
        self.assertNotRegex(worker, r'cache\.add(?:All)?\(|periodicsync|setInterval')
        self.assertNotIn('fetch(', worker.split('self.addEventListener("fetch"', 1)[0])

