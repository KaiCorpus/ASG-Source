"""Offline privacy boundary regression for the sanitized export, with no real data/network."""
import os, sys, unittest
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"source"))
import server_authorize as oauth
import server_photos as photos

GOOD_PRIVACY="https://policy.demo-asg.org/privacy"
GOOD_TERMS="https://policy.demo-asg.org/terms"
GOOD_CONTACT="https://policy.demo-asg.org/contact"
class ReleasePrivacyTests(unittest.TestCase):
    def test_oauth_policy_missing_blocks_before_credentials_or_listener(self):
        with patch.dict(os.environ,{},clear=True), patch.object(Path,"read_text",side_effect=AssertionError("read credentials")), patch.object(oauth,"HTTPServer",side_effect=AssertionError("opened listener")), patch.object(oauth,"urlopen",side_effect=AssertionError("network")):
            with self.assertRaisesRegex(ValueError,"policy|terms"):
                oauth.authorize(0)

    def test_oauth_policy_is_explicit_and_escaped(self):
        with patch.dict(os.environ,{
                "ATH_PRIVACY_POLICY_URL": GOOD_PRIVACY+"?a=1&b=2",
                "ATH_TERMS_URL":GOOD_TERMS},clear=True):
            page=oauth.policy_notice()
        self.assertIn(GOOD_PRIVACY+"?a=1&amp;b=2",page)
        self.assertIn(GOOD_TERMS,page)
        self.assertIn("name=\"agree\"",page)
        self.assertIn("required",page)

    def test_oauth_rejects_unsafe_policy_url_before_network(self):
        for bad in ("","http://policy.demo-asg.org/privacy",
                    "https://user:pass@policy.demo-asg.org/privacy", "https://@policy.demo-asg.org/privacy", "https://policy.demo-asg.org:/privacy", "https://policy.demo-asg.org/{TERMS_URL}",
                    "https://policy.demo-asg.org/\"x","https://127.0.0.1/privacy",
                    "https://example.invalid/privacy", "https://policy.demo-asg.org:9999/privacy",
                    "https://policy.demo-asg.org/privacy\nx"):
            with self.subTest(bad=bad), patch.dict(os.environ,{"ATH_PRIVACY_POLICY_URL":bad,"ATH_TERMS_URL":GOOD_TERMS},clear=True),patch.object(Path,"read_text",side_effect=AssertionError("read credentials")):
                with self.assertRaises(ValueError): oauth.authorize(0)

    def test_photo_contact_is_required_before_network(self):
        with patch.dict(os.environ,{},clear=True),patch.object(photos,"build_opener",side_effect=AssertionError("network reached")):
            with self.assertRaisesRegex(ValueError,"contact"):
                photos.read_url(photos.API,{"commons.wikimedia.org"},100)

    def test_remote_photo_optin_required_even_with_valid_contact(self):
        with patch.dict(os.environ,{"ATH_PHOTO_CONTACT_URL":GOOD_CONTACT},clear=True),patch.object(photos,"build_opener",side_effect=AssertionError("network reached")):
            with self.assertRaisesRegex(ValueError,"disabled"):
                photos.read_url(photos.API,{"commons.wikimedia.org"},100)
    def test_photo_agent_contains_only_configured_contact(self):
        with patch.dict(os.environ,{"ATH_PHOTO_CONTACT_URL":GOOD_CONTACT},clear=True):
            self.assertEqual(photos.photo_user_agent(),f"ASG/1.0 (+{GOOD_CONTACT})")
        for bad in ("http://policy.demo-asg.org/contact","https://example.invalid/contact","https://a:b@policy.demo-asg.org/contact","https://@policy.demo-asg.org/contact","https://policy.demo-asg.org:/contact","https://policy.demo-asg.org/contact\nfake"):
            with self.subTest(bad=bad),patch.dict(os.environ,{"ATH_PHOTO_CONTACT_URL":bad},clear=True):
                with self.assertRaises(ValueError): photos.photo_user_agent()

if __name__=="__main__":unittest.main()

