from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, validator
import uuid
import httpx
import re
import gzip
import zlib
from typing import Optional
from bs4 import BeautifulSoup
import logging
import asyncio
import ipaddress

app = FastAPI()

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
logger = logging.getLogger("preview_proxy")


class PreviewRequest(BaseModel):
    domain: str
    ip: str
    protocol: Optional[str] = None
    path: Optional[str] = None

    @validator("domain")
    def validate_domain(cls, v):
        domain_pattern = r"^([a-z0-9]+(-[a-z0-9]+)*\.)+[a-z]{2,}$"
        if not re.match(domain_pattern, v, re.IGNORECASE):
            raise ValueError("Invalid domain format")
        return v.lower()

    @validator("ip")
    def validate_ip(cls, v):
        ip_pattern = r"^(?:(?:25[0-5]|2[0-4][0-9]|[01]?[0-9][0-9]?)\.){3}(?:25[0-5]|2[0-4][0-9]|[01]?[0-9][0-9]?)$"
        if not re.match(ip_pattern, v):
            raise ValueError("Invalid IP address format")
        # No private, loopback or cloud-metadata targets
        if not ipaddress.ip_address(v).is_global:
            raise ValueError("Only public IP addresses can be previewed")
        return v

    @validator("protocol")
    def validate_protocol(cls, v):
        if not v:
            return None
        v = v.lower()
        if v not in ("http", "https"):
            raise ValueError("Protocol must be http or https")
        return v

    @validator("path")
    def normalize_path(cls, v):
        if not v:
            return None
        v = v.strip()
        if not v:
            return None
        if not v.startswith("/"):
            v = "/" + v
        return v


preview_links = {}


async def block_internal(request):
    # Runs on every hop, so a redirect cannot reach an internal address either
    infos = await asyncio.get_running_loop().getaddrinfo(request.url.host, None)
    if not all(ipaddress.ip_address(i[4][0]).is_global for i in infos):
        raise HTTPException(status_code=403, detail="Target resolves to a non-public address")


@app.post("/api/preview-link")
async def generate_preview_link(req: PreviewRequest):
    if not req.domain or not req.ip:
        raise HTTPException(status_code=400, detail="Domain and IP required")
    preview_id = str(uuid.uuid4())[:8]
    preview_links[preview_id] = {
        "domain": req.domain,
        "ip": req.ip,
        "protocol": req.protocol,
        "path": req.path,
        # One connection pool per preview, so assets reuse the TLS connection
        "transport": httpx.AsyncHTTPTransport(verify=False),
    }
    return {"previewUrl": f"/preview/{preview_id}/"}


@app.get("/api/preview/{preview_id}/status")
async def check_preview_status(preview_id: str):
    data = preview_links.get(preview_id)
    if not data:
        raise HTTPException(status_code=404, detail="Preview link not found")
    return {
        "exists": True,
        "domain": data["domain"],
        "ip": data["ip"],
        "protocol": data.get("protocol"),
        "path": data.get("path"),
    }


def rewrite_css_urls(css: str, prefix: str) -> str:
    # Rewrite all url(/...) not already /preview/
    return re.sub(r"url\(\s*['\"]?/(?!preview/)", f"url({prefix}", css)


@app.api_route(
    "/preview/{preview_id}/{full_path:path}",
    methods=["GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"],
)
async def preview_proxy(preview_id: str, full_path: str = "", request: Request = None):
    data = preview_links.get(preview_id)
    if not data:
        raise HTTPException(status_code=404, detail="Preview link not found")

    domain = data["domain"]
    ip = data["ip"]
    preferred_protocol = data.get("protocol")
    base_path = data.get("path") or ""

    # Build path to target
    query_string = str(request.query_params) if request.query_params else ""

    if base_path and full_path:
        if base_path.endswith("/"):
            joined_path = base_path + full_path
        else:
            joined_path = base_path + "/" + full_path
    elif base_path:
        joined_path = base_path
    else:
        joined_path = "/" + full_path if full_path else ""

    if query_string:
        if "?" in joined_path:
            joined_path = f"{joined_path}&{query_string}"
        else:
            joined_path = f"{joined_path}?{query_string}"

    # Reuse whichever scheme worked first, so assets don't each retry a dead HTTPS
    working = preferred_protocol or data.get("scheme")
    protocol_order = [working] if working else ["https", "http"]

    for scheme in protocol_order:
        if scheme is None:
            continue

        target_url = f"{scheme}://{ip}{joined_path}"
        headers = {}
        for key, value in request.headers.items():
            if key.lower() not in [
                "connection",
                "keep-alive",
                "proxy-authenticate",
                "proxy-authorization",
                "te",
                "trailers",
                "upgrade",
                "transfer-encoding",
                "host",
                "accept-encoding",
            ]:
                headers[key] = value
        headers["host"] = domain
        headers["accept-encoding"] = "identity"

        try:
            body = None
            if request.method in ("POST", "PUT", "PATCH"):
                body = await request.body()

            # Not closed on purpose: closing the client would close the shared pool.
            # A new client per request keeps cookies from being stored here.
            client = httpx.AsyncClient(
                transport=data["transport"],
                timeout=httpx.Timeout(15.0, connect=10.0),
                follow_redirects=True,
                event_hooks={"request": [block_internal]},
            )
            resp = await client.request(
                request.method,
                target_url,
                headers=headers,
                content=body,
            )
            data["scheme"] = scheme

            raw_content = await resp.aread()
            content_encoding = resp.headers.get("content-encoding", "").lower().strip()

            if content_encoding and content_encoding != "identity":
                try:
                    if "gzip" in content_encoding or "x-gzip" in content_encoding:
                        content = gzip.decompress(raw_content)
                    elif "deflate" in content_encoding:
                        try:
                            content = zlib.decompress(raw_content)
                        except zlib.error:
                            content = zlib.decompress(raw_content, -zlib.MAX_WBITS)
                    elif "br" in content_encoding:
                        try:
                            import brotli
                            content = brotli.decompress(raw_content)
                        except (ImportError, Exception):
                            content = raw_content
                    else:
                        content = raw_content
                except Exception:
                    content = raw_content
            else:
                content = raw_content

            status_code = resp.status_code
            response_headers_dict = dict(resp.headers)

            excluded_headers = [
                "connection",
                "keep-alive",
                "proxy-authenticate",
                "proxy-authorization",
                "te",
                "trailers",
                "upgrade",
                "transfer-encoding",
                "content-encoding",
                "content-length",
                "x-frame-options",
                "frame-ancestors",
                "content-security-policy",
                "content-security-policy-report-only",
            ]
            response_headers: dict[str, str] = {}
            for key, value in response_headers_dict.items():
                if key.lower() not in excluded_headers:
                    response_headers[key] = value

            if "content-encoding" in response_headers:
                del response_headers["content-encoding"]

            content_type = response_headers_dict.get("content-type")
            preview_prefix = f"/preview/{preview_id}/"
            charset = resp.encoding if getattr(resp, "encoding", None) else "utf-8"

            if content_type:
                lower_type = content_type.lower()
                if "text/html" in lower_type:
                    try:
                        html_text = content.decode(charset, errors="ignore")
                        soup = BeautifulSoup(html_text, "html.parser")

                        base_tag = soup.find("base")
                        if base_tag:
                            base_tag.extract()

                        for tag in soup.find_all(True):
                            for attr in ["src", "href", "action", "poster", "data", "content"]:
                                if attr in tag.attrs:
                                    url = tag.attrs[attr]
                                    if not isinstance(url, str):
                                        continue
                                    try:
                                        if url.startswith("//"):
                                            tag.attrs[attr] = "https:" + url
                                            continue
                                        if url.startswith("/") and not url.startswith("/preview/"):
                                            tag.attrs[attr] = preview_prefix + url.lstrip("/")
                                            continue
                                        if not url.startswith("http") and not url.startswith("/"):
                                            tag.attrs[attr] = preview_prefix + url
                                            continue
                                        if "?" in url and url.startswith("/"):
                                            base_url, query = url.split("?", 1)
                                            tag.attrs[attr] = (
                                                preview_prefix + base_url.lstrip("/") + "?" + query
                                            )
                                    except Exception as e:
                                        logger.warning(f"Failed to rewrite URL {url}: {e}")

                        for style_tag in soup.find_all("style"):
                            if style_tag.string:
                                try:
                                    style_tag.string = rewrite_css_urls(style_tag.string, preview_prefix)
                                except Exception as e:
                                    logger.warning(f"Failed to rewrite CSS in <style>: {e}")

                        for tag in soup.find_all(style=True):
                            try:
                                tag["style"] = rewrite_css_urls(tag["style"], preview_prefix)
                            except Exception as e:
                                logger.warning(f"Failed to rewrite inline style: {e}")

                        content = soup.encode(charset)
                    except Exception as ex:
                        logger.error(f"Error processing HTML content: {ex}")
                elif "text/css" in lower_type:
                    try:
                        css_text = content.decode(charset, errors="ignore")
                        content = rewrite_css_urls(css_text, preview_prefix).encode(charset)
                    except Exception as e:
                        logger.error(f"Error processing CSS content: {e}")

            if content is None:
                content = raw_content

            response_headers["content-length"] = str(len(content))
            return Response(
                content=content,
                status_code=status_code,
                headers=response_headers,
                media_type=content_type,
            )

        except HTTPException:
            raise
        except httpx.TimeoutException:
            logger.error(f"Timeout while connecting to {target_url}")
            if scheme == "https":
                continue
            raise HTTPException(
                status_code=504,
                detail=f"Connection timeout. The server at {ip} is not responding. Please verify the IP address is correct.",
            )
        except httpx.ConnectError:
            logger.error(f"Connection error while connecting to {target_url}")
            if scheme == "https":
                continue
            raise HTTPException(
                status_code=502,
                detail=f"Cannot connect to {ip}. Please verify the IP address is correct and the server is accessible.",
            )
        except httpx.HTTPStatusError as e:
            logger.error(f"HTTP status error {e.response.status_code} while connecting to {target_url}")
            raise HTTPException(
                status_code=e.response.status_code,
                detail=f"Server returned error: {e.response.status_code}",
            )
        except Exception as e:
            logger.exception(f"Unexpected error while connecting to {target_url}: {e}")
            if scheme == "https":
                continue
            raise HTTPException(
                status_code=502,
                detail=f"Error connecting to {ip}: {str(e)}",
            )

    raise HTTPException(
        status_code=502,
        detail=f"Could not connect to {domain} at {ip}. Please verify the IP address is correct and the server is accessible.",
    )


@app.get("/")
async def root():
    return {"message": "HostPreview API"}
