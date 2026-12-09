"""HTTP fixture for container integration only. No external network requests."""

from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from time import sleep
from urllib.parse import urlsplit


class Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        path = urlsplit(self.path).path
        if path == "/cn/forum-5268-1.html":
            body = """
            <div id="fd_page_top"><a href="forum-5268-1.html?filter=dateline">1</a></div>
            <div id="threadlisttableid" summary="forum_5268">
            <div id="normalthread_920001"><a class="list-tit" href="thread-920001-1-1.html">Fixture</a></div>
            </div>
            """
        elif path in {f"/cn/thread-920001-{page}-1.html" for page in (1, 2, 3)}:
            page = int(path.split("-")[2])
            if page == 2 and not Path("/tmp/pvi-page-two-seen").exists():
                Path("/tmp/pvi-page-two-seen").touch()
                sleep(15)
            op = """
            <div id="post_420"><div class="authi"><em class="fmty">荣耀Power2</em></div>
            <div id="postmessage_420">蜂窝数据断流</div></div>
            """
            body = f"""
            <h1 id="thread_subject">Fixture</h1>{op if page == 1 else ""}
            <a href="thread-920001-3-1.html">3</a>
            <div id="post_{420 + page}"><div class="authi"><em class="fmty">荣耀Power2</em></div>
            <div id="postmessage_{420 + page}">第 {page} 页：导航定位漂移</div></div>
            """  # noqa: RUF001
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        try:
            self.wfile.write(body.encode())
        except (BrokenPipeError, ConnectionResetError):
            pass


if __name__ == "__main__":
    HTTPServer(("0.0.0.0", 8090), Handler).serve_forever()
