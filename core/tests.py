from django.conf import settings
from django.template import Context, Template
from django.test import TestCase, override_settings


class CachebustStaticTagTests(TestCase):
    """core.templatetags.cachebust -- fixes the "edited CSS, still looks
    old until I hard refresh" local-dev annoyance. See the tag's own
    docstring for why: DEBUG mode serves static files from an unversioned
    url with no explicit Cache-Control header, which browsers then cache
    on their own heuristic terms."""

    def _render(self):
        template = Template("{% load cachebust %}{% cachebust_static 'css/theme.css' %}")
        return template.render(Context({}))

    @override_settings(DEBUG=True)
    def test_appends_the_file_mtime_as_a_version_query_param_in_debug(self):
        rendered = self._render()
        disk_path = settings.STATICFILES_DIRS[0] / "css/theme.css"
        expected_version = int(disk_path.stat().st_mtime)
        self.assertIn(f"?v={expected_version}", rendered)

    @override_settings(DEBUG=False)
    def test_is_a_plain_passthrough_outside_debug(self):
        """Production already gets real cache-busting for free from
        WhiteNoise's hashed manifest filenames (see STATICFILES_STORAGE in
        settings.py) -- this tag must not add its own query string on top
        of that there, it would be redundant at best."""
        rendered = self._render()
        self.assertNotIn("?v=", rendered)
