"""Tests for independently reusable new-request template blocks."""

import unittest
from pathlib import Path

from jinja2 import ChoiceLoader, DictLoader, Environment, FileSystemLoader


class NewRequestTemplateTests(unittest.TestCase):
    def setUp(self):
        templates = Path(__file__).resolve().parents[1] / "productionsystem/webapp/templates"
        self.environment = Environment(loader=ChoiceLoader([
            DictLoader({
                "rearranged.html": """
                    {% extends "newrequest_template.html" %}
                    {% block form_content %}
                    <div id="upload-section">{{ self.parametricjobs_upload() }}</div>
                    <div id="preview-section">{{ self.parametricjobs_preview() }}</div>
                    {% endblock %}
                """,
                "legacy.html": """
                    {% extends "newrequest_template.html" %}
                    {% block parametricjobs_content %}{{ super() }}{% endblock %}
                """,
            }),
            FileSystemLoader(str(templates)),
        ]))

    def test_default_and_legacy_blocks_render_both_components_once(self):
        for template in ("newrequest_template.html", "legacy.html"):
            with self.subTest(template=template):
                rendered = self.environment.get_template(template).render()
                for element_id in ("parametricjobs_excel", "parametricjobs_status",
                                   "parametricjobs_summary"):
                    self.assertEqual(rendered.count(f'id="{element_id}"'), 1)

    def test_form_override_can_place_components_independently(self):
        rendered = self.environment.get_template("rearranged.html").render()
        upload = rendered.split('<div id="upload-section">', 1)[1].split("</div>", 1)[0]
        preview = rendered.split('<div id="preview-section">', 1)[1].split("</div>", 1)[0]
        self.assertIn('id="parametricjobs_excel"', upload)
        self.assertNotIn('id="parametricjobs_summary"', upload)
        self.assertIn('id="parametricjobs_summary"', preview)
        self.assertEqual(rendered.count('id="parametricjobs_excel"'), 1)
        self.assertEqual(rendered.count('id="parametricjobs_summary"'), 1)


if __name__ == "__main__":
    unittest.main()
