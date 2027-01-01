"""No-network newsroom safety regressions with wholly synthetic transport replies."""
import gzip, io, json, os, socket, sys, tempfile, unittest
from pathlib import Path
from unittest.mock import patch
from datetime import datetime, timezone

interfaces={line.split(':',1)[0].strip() for line in Path('/proc/net/dev').read_text().splitlines()[2:] if ':' in line}
if interfaces != {'lo'} or any(line.split()[1]=='00000000' for line in Path('/proc/net/route').read_text().splitlines()[1:]):
    raise SystemExit('Run only in isolated network namespace')
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "source"))
import newsroom as n, server_newsroom as desk, news_auto_queue as q

URL="https://feeds.bbci.co.uk/news/world/rss.xml"
class Reply(io.BytesIO):
    def __init__(self, body=b"", status=200, headers=None):
        super().__init__(body)
        self.status=status; self.headers={k.lower():v for k,v in (headers or {}).items()}
    def getheader(self,name,default=None):
        return self.headers.get(name.lower(),default)
class Connection:
    def __init__(self, reply):
        self.reply=reply
    def request(self,*args,**kw): pass
    def getresponse(self): return self.reply
    def close(self): self.reply.close()

class IngestSafety(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(prefix="asg-ingest-safety-")
        self.addCleanup(self.temp.cleanup)
        self.base=Path(self.temp.name)
        self.flags=patch.dict(os.environ, {"NEWSROOM_AUTO_INGEST":"1","NEWSROOM_USE_DEFAULT_FEEDS":"0","NEWSROOM_SOURCES":str(self.base/"feeds.json")})
        self.flags.start();self.addCleanup(self.flags.stop)
    def test_01_disabled_fetch_and_poll_have_no_io(self):
        with patch.dict(os.environ,{"NEWSROOM_AUTO_INGEST":"0"}),patch.object(q,"DATA",self.base/"not-created"),patch.object(n,"ingest_all",side_effect=AssertionError("ingestion was called")):
            self.assertEqual(desk.poll()["status"],"ingest_disabled")
            self.assertFalse((self.base/"not-created").exists())
        with patch.dict(os.environ,{"NEWSROOM_AUTO_INGEST":"0"}),patch.object(socket,"getaddrinfo",side_effect=AssertionError("resolved DNS while disabled")):
            with self.assertRaises(n.NewsroomError): n._get(URL)
    def test_02_missing_and_invalid_config_fail_closed(self):
        p=self.base/"feeds.json"
        with patch.object(n,"SOURCE_PATH",p):
            self.assertEqual(n.load_source_config(),[])
            p.write_text("{")
            with self.assertRaises(n.NewsroomError): n.load_source_config()
            p.write_text(json.dumps({"sources":[{"id":"bad","kind":"rss","url":"file:///tmp/placeholder"}]}))
            with self.assertRaises(n.NewsroomError): n.load_source_config()
    def test_03_default_feeds_require_explicit_opt_in(self):
        p=self.base/"feeds.json"
        with patch.object(n,"SOURCE_PATH",p),patch.dict(os.environ,{"NEWSROOM_USE_DEFAULT_FEEDS":"1"}):
            self.assertEqual(n.load_source_config(),[])  # explicitly named missing config never falls back
            with patch.dict(os.environ,{},clear=True):
                os.environ["NEWSROOM_USE_DEFAULT_FEEDS"]="1"
                rows=n.load_source_config()
                self.assertTrue(any(r["active"] for r in rows))
    def test_04_no_local_url_http_or_other_host(self):
        with patch.object(socket,"getaddrinfo",side_effect=AssertionError("DNS called for disallowed URL")):
            for url in ("file:///tmp/placeholder","http://feeds.bbci.co.uk/x","https://localhost/","https://127.0.0.1/","https://feeds.bbci.co.uk.attacker.invalid/","https://feeds.bbci.co.uk:444/","https://u:p@feeds.bbci.co.uk/","https://feeds.bbci.co.uk\\\\@localhost/","https://feeds.bbci.co.uk/\\n"):
                with self.subTest(url=url):
                    with self.assertRaises(n.NewsroomError): n._get(url)
    def test_05_private_or_mixed_dns_denied(self):
        for ip in ("127.0.0.1","10.0.0.1","169.254.1.1","100.64.0.1","::1","fc00::1","::ffff:10.1.2.3"):
            family=socket.AF_INET6 if ":" in ip else socket.AF_INET
            addr=(ip,443,0,0) if family==socket.AF_INET6 else (ip,443)
            with patch.object(socket,"getaddrinfo",return_value=[(socket.AF_INET,socket.SOCK_STREAM,6,"",("8.8.8.8",443)),(family,socket.SOCK_STREAM,6,"",addr)]),patch.object(socket,"socket",side_effect=AssertionError("opened socket despite rejected DNS")):
                with self.subTest(ip=ip):
                    with self.assertRaises(n.NewsroomError): n._get(URL)
    def test_06_redirect_rechecked_and_bounded(self):
        with patch.object(n,"_feed_connection",return_value=Connection(Reply(status=302,headers={"location":"http://127.0.0.1/"}))) as transport:
            with self.assertRaises(n.NewsroomError): n._get(URL)
            self.assertEqual(transport.call_count,1)
        with patch.object(n,"_feed_connection",side_effect=lambda *a: Connection(Reply(status=302,headers={"location":"/again"}))) as transport:
            with self.assertRaises(n.NewsroomError): n._get(URL)
            self.assertEqual(transport.call_count,n.MAX_REDIRECTS+1)
    def test_11_redirect_control_char_rejected(self):
        with patch.object(n,"_feed_connection",return_value=Connection(Reply(status=302,headers={"location":" /elsewhere"}))) as transport:
            with self.assertRaises(n.NewsroomError): n._get(URL)
            self.assertEqual(transport.call_count,1)
    def test_12_reject_short_content_length(self):
        with patch.object(n,"_feed_connection",return_value=Connection(Reply(b"x",headers={"content-length":"2"}))):
            with self.assertRaises(n.NewsroomError): n._get(URL)
    def test_13_tls_connect_uses_validated_ip_and_host(self):
        address=(socket.AF_INET,socket.SOCK_STREAM,6,"",("8.8.8.8",443))
        with patch.object(socket,"getaddrinfo",return_value=[address]) as lookup:
            conn=n._feed_connection(n._validate_feed_url(URL),1)
            self.assertEqual(lookup.call_count,1)
        with patch.object(socket,"socket") as raw,patch.object(conn._context,"wrap_socket") as wrap,patch.object(socket,"getaddrinfo",side_effect=AssertionError("re-resolved checked host")):
            conn.connect()
            raw.return_value.connect.assert_called_once_with(("8.8.8.8",443))
            wrap.assert_called_once_with(raw.return_value,server_hostname="feeds.bbci.co.uk")
    def test_14_explicit_sources_cannot_override_disabled_or_removed_config(self):
        cfg=self.base/"feeds.json";cfg.write_text("[]")
        backend=desk.NewsDatabase(self.base/"fixture.sqlite3")
        source={"id":"fixture","name":"Fixture","kind":"rss","url":URL,"active":True}
        with patch.object(n,"SOURCE_PATH",cfg),patch.object(n,"_BACKEND_OVERRIDE",backend),patch.object(n,"fetch_source",side_effect=AssertionError("unconfigured source requested")):
            with self.assertRaises(n.NewsroomError): n.ingest_all(sources=[source])
    def test_15_reject_xml_dtd_and_entity(self):
        with patch.object(n,"_get",return_value=b'<!DOCTYPE rss [<!ENTITY bad "fixture">]><rss>&bad;</rss>'):
            with self.assertRaises(n.NewsroomError): n.fetch_rss({"url":URL})
    def test_17_legacy_state_roundtrip(self):
        path=self.base/"queue-state.json"
        q.save(path,{"status":"synthetic"})
        self.assertEqual(q.load(path,{}),{"status":"synthetic"})
        self.assertEqual(list(self.base.iterdir()),[path])
    def test_16_legacy_state_corruption_and_default_selection(self):
        p=self.base/"legacy.json";p.write_text("{")
        with self.assertRaises(ValueError): q.load(p,{})
        with patch.object(q,"AUTO_SELECT_ENABLED",False),patch.object(q.urllib.request,"build_opener",side_effect=AssertionError("legacy selection attempted network")):
            with self.assertRaises(ValueError): q.fetch_events()

    def test_07_compressed_and_expanded_body_bounded(self):
        with patch.object(n,"MAX_FEED_BYTES",32),patch.object(n,"MAX_EXPANDED_BYTES",64):
            for body,headers in [(b"a"*33,{}),(b"",{"content-length":"99"}),(gzip.compress(b"x"*65),{"content-encoding":"gzip"}),(b"not-gzip",{"content-encoding":"gzip"}),(b"x",{"content-encoding":"br"})]:
                with self.subTest(headers=headers,size=len(body)),patch.object(n,"_feed_connection",return_value=Connection(Reply(body,headers=headers))):
                    with self.assertRaises(n.NewsroomError): n._get(URL)
        with patch.object(n,"_feed_connection",return_value=Connection(Reply(gzip.compress(b"fixture"),headers={"content-encoding":"gzip"}))):
            self.assertEqual(n._get(URL),b"fixture")
    def test_08_attempts_and_retry_delay_bounded(self):
        with patch.object(n,"_feed_connection",side_effect=lambda *a: Connection(Reply(status=503,headers={"retry-after":"999999"}))) as transport,patch.object(n.time,"sleep") as sleep:
            with self.assertRaises(n.NewsroomError): n._get(URL,attempts=10000)
            self.assertEqual(transport.call_count,n.MAX_ATTEMPTS)
            self.assertEqual(sleep.call_count,n.MAX_ATTEMPTS-1)
            self.assertTrue(all(c.args[0] <= n.MAX_RETRY_DELAY for c in sleep.call_args_list))
    def test_09_explicit_config_removal_disables_historical_rows(self):
        cfg=self.base/"feeds.json"
        source={"id":"fixture","name":"Fixture","kind":"rss","url":URL,"active":True}
        cfg.write_text(json.dumps([source]))
        backend=desk.NewsDatabase(self.base/"fixture.sqlite3")
        with patch.object(n,"SOURCE_PATH",cfg), patch.object(n,"_BACKEND_OVERRIDE",backend):
            n.ensure_schema()
            self.assertEqual(len(n.source_rows()),1)
            cfg.unlink()
            n.sync_sources()
            self.assertEqual(n.source_rows(),[])
    def test_10_config_requires_explicit_active_boolean(self):
        cfg=self.base/"feeds.json"
        source={"id":"fixture","name":"Fixture","kind":"rss","url":URL}
        with patch.object(n,"SOURCE_PATH",cfg):
            cfg.write_text(json.dumps([source]));self.assertFalse(n.load_source_config()[0]["active"])
            cfg.write_text(json.dumps([{**source,"active":"false"}]))
            with self.assertRaises(n.NewsroomError): n.load_source_config()

if __name__=="__main__":unittest.main(verbosity=2)

