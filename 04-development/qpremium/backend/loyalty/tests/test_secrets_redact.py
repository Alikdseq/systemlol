from django.test import SimpleTestCase, override_settings

from loyalty.secrets_redact import redact_secrets


class SecretsRedactTests(SimpleTestCase):
    @override_settings(TELEGRAM_BOT_TOKEN="123456789:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw")
    def test_redacts_url_and_settings_token(self):
        raw = (
            "Client error '403 Forbidden' for url "
            "'https://api.telegram.org/bot123456789:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw/sendMessage'"
        )
        out = redact_secrets(raw)
        self.assertNotIn("AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw", out)
        self.assertNotIn("123456789:AAH", out)
        self.assertIn("/bot***:***/", out)

    def test_redacts_bare_token_shape(self):
        out = redact_secrets("boom 999888777:BBBccccccccccccccccccccccccccccccc end")
        self.assertNotIn("999888777:BBB", out)
        self.assertIn("***:***", out)
