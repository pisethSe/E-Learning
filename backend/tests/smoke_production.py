"""Read-only smoke test against the deployed production API.

Usage: venv/bin/python tests/smoke_production.py [BASE_URL]

Never mutates production data: only GET requests and one deliberately
failed login (401 expected).
"""

import json
import re
import sys

import httpx

BASE_URL = (sys.argv[1] if len(sys.argv) > 1 else "https://e-learning-j2s4.onrender.com").rstrip("/")
USER_SITE = "https://e-learning-grade-a-front.onrender.com"
ADMIN_SITE = "https://e-learning-grade-a-admin.onrender.com"

results = []


def check(name, condition, detail=""):
    results.append((name, bool(condition), detail))


def main():
    client = httpx.Client(timeout=60, follow_redirects=False)

    # 1. health
    r = client.get(f"{BASE_URL}/health")
    check("GET /health -> 200 healthy", r.status_code == 200 and r.json().get("status") == "healthy", str(r.status_code))

    # 2. root
    r = client.get(f"{BASE_URL}/")
    body = r.json() if r.status_code == 200 else {}
    check("GET / -> online + cloudinary", r.status_code == 200 and body.get("status") == "online" and body.get("storage_backend") == "cloudinary", body.get("storage_backend", ""))

    # 3. API docs hidden in production
    r = client.get(f"{BASE_URL}/docs")
    check("GET /docs -> hidden (404)", r.status_code == 404, str(r.status_code))
    r = client.get(f"{BASE_URL}/openapi.json")
    check("GET /openapi.json -> hidden (404)", r.status_code == 404, str(r.status_code))

    # 4. catalog
    r = client.get(f"{BASE_URL}/api/resources/")
    resources = r.json() if r.status_code == 200 else []
    # The library is expected to hold hundreds of real files; the exact count
    # moves as content is added, so guard the order of magnitude rather than a
    # fixed number (placeholder rows are unpublished, not deleted).
    check("GET /api/resources/ -> 200 with the full library", r.status_code == 200 and len(resources) >= 600, f"{len(resources)} resources")
    check("every resource is published", all(item.get("is_published") for item in resources))

    # 5. catalog reference lists
    for path, key in [
        ("/api/resources/grades/list", "grades"),
        ("/api/resources/subjects/list", "subjects"),
        ("/api/resources/categories/list", "categories"),
    ]:
        r = client.get(f"{BASE_URL}{path}")
        check(f"GET {path} -> 200", r.status_code == 200 and key in r.json(), str(r.status_code))

    # 6. events
    r = client.get(f"{BASE_URL}/api/events/")
    check("GET /api/events/ -> 200", r.status_code == 200 and isinstance(r.json(), list), f"{len(r.json()) if r.status_code == 200 else r.status_code} events")

    # 7. single resource + Cloudinary asset reachable
    with_file = next((item for item in resources if str(item.get("file_path", "")).startswith("https://")), None)
    if with_file:
        single = client.get(f"{BASE_URL}/api/resources/{with_file['id']}")
        check("GET /api/resources/{id} -> 200", single.status_code == 200, str(single.status_code))
        asset = client.get(with_file["file_path"])
        check("Cloudinary asset publicly reachable", asset.status_code == 200, f"{asset.status_code} {with_file['file_path'][:70]}")

    # 7b. documents are served through signed delivery URLs
    documents = [item for item in resources if item.get("file_type") == "document"]
    pdf_id = next(
        (item["id"] for item in documents if str(item.get("file_path", "")).endswith(".pdf")),
        None,
    )
    if pdf_id:
        view = client.get(f"{BASE_URL}/api/resources/{pdf_id}/view", follow_redirects=False)
        location = view.headers.get("location", "")
        check("document view -> signed redirect", view.status_code == 302 and ("api.cloudinary.com" in location or "private" in location), f"{view.status_code} {location[:60]}")
        pdf = client.get(location, follow_redirects=True)
        check("signed document download works", pdf.status_code == 200 and len(pdf.content) > 0, f"{pdf.status_code} {len(pdf.content)} bytes")
        # regular documents redirect to a signed URL (the CDN handles ranges),
        # so follow the redirect before judging the response.
        ranged = client.get(
            f"{BASE_URL}/api/resources/{pdf_id}/view",
            headers={"Range": "bytes=0-99"},
            follow_redirects=True,
        )
        check("ranged document request (PDF viewers)", ranged.status_code in (200, 206) and len(ranged.content) > 0, f"{ranged.status_code} {len(ranged.content)} bytes")

    # 7e. oversized documents stored as parts stream correctly
    chunked = [
        item
        for item in documents
        if item.get("cloudinary_public_id") is None
        and item.get("file_path") is None
        and not item.get("external_url")
    ]
    if chunked:
        head = client.get(f"{BASE_URL}/api/resources/{chunked[0]['id']}/view")
        check("chunked (oversized) document streams", head.status_code == 200 and int(head.headers.get("content-length", 0)) > 0, f"{head.status_code} {head.headers.get('content-length', '?')} bytes")
        ranged_chunk = client.get(
            f"{BASE_URL}/api/resources/{chunked[0]['id']}/view",
            headers={"Range": "bytes=0-49"},
        )
        check("chunked document supports ranges", ranged_chunk.status_code in (200, 206) and len(ranged_chunk.content) == min(50, int(head.headers.get("content-length", 0))), f"{ranged_chunk.status_code}")

    # 7c. no resource still points at a local (ephemeral) upload path
    stranded = [item["id"] for item in resources if str(item.get("file_path", "")).startswith("/uploads/")]
    check("no stranded local file paths", not stranded, (f"{len(stranded)} stranded: {stranded[:5]}" if stranded else "all cloud/url"))

    # 7c-bis. no published resource links to placeholder/example content
    placeholders = [
        item["id"]
        for item in resources
        if "example.com" in str(item.get("file_path", ""))
        or "example.com" in str(item.get("external_url", ""))
    ]
    check(
        "no published placeholder (example.com) links",
        not placeholders,
        f"{len(placeholders)} placeholder rows: {placeholders[:5]}" if placeholders else "none",
    )

    # 7c-ter. every published resource has a stored file or an external URL
    unreachable = [
        item["id"]
        for item in resources
        if not str(item.get("file_path", "")).strip()
        and not str(item.get("external_url", "")).strip()
    ]
    check(
        "every published resource has a file source",
        not unreachable,
        f"{len(unreachable)} without source: {unreachable[:5]}" if unreachable else "all have a source",
    )

    # 7d. gzip + ETag revalidation keep the catalog cheap
    plain = client.get(f"{BASE_URL}/api/resources/")
    compressed = client.get(f"{BASE_URL}/api/resources/", headers={"Accept-Encoding": "gzip"})
    check("catalog gzip enabled", compressed.headers.get("content-encoding") == "gzip", compressed.headers.get("content-encoding") or "none")
    etag = plain.headers.get("etag")
    revalidated = client.get(f"{BASE_URL}/api/resources/", headers={"If-None-Match": etag or ""})
    check("catalog supports 304 revalidation", revalidated.status_code == 304, f"{revalidated.status_code} (etag={bool(etag)})")

    # 8. auth is enforced
    r = client.post(f"{BASE_URL}/api/auth/login", json={"email": "intruder@test.local", "password": "nope"})
    check("wrong login -> 401", r.status_code == 401, str(r.status_code))
    r = client.get(f"{BASE_URL}/api/admin/stats")
    check("admin stats without session -> 401/403", r.status_code in (401, 403), str(r.status_code))
    r = client.get(f"{BASE_URL}/api/admin/resources")
    check("admin resources without session -> 401/403", r.status_code in (401, 403), str(r.status_code))

    # 9. CORS preflight for both frontend sites
    for origin in (USER_SITE, ADMIN_SITE):
        r = client.options(
            f"{BASE_URL}/api/resources/",
            headers={
                "Origin": origin,
                "Access-Control-Request-Method": "GET",
                "Access-Control-Request-Headers": "content-type",
            },
        )
        allowed = r.headers.get("access-control-allow-origin")
        check(f"CORS allows {origin}", r.status_code in (200, 204) and allowed == origin, f"status={r.status_code} allow={allowed}")

    # 10. frontend sites live
    for site in (USER_SITE, ADMIN_SITE):
        r = client.get(f"{site}/")
        check(f"frontend live: {site}", r.status_code == 200, str(r.status_code))
        deep = "/grade/12" if "front" in site else "/upload/photo"
        r = client.get(f"{site}{deep}")
        check(f"SPA rewrite works ({deep})", r.status_code == 200, str(r.status_code))

        # a bundle built without VITE_API_BASE_URL still points at localhost
        scripts = re.findall(r'src="(/assets/[^"]+\.js)"', r.text if r.status_code == 200 else "")
        bad_bundles = []
        for script in scripts[:3]:
            bundle = client.get(f"{site}{script}")
            if "127.0.0.1:8000" in bundle.text:
                bad_bundles.append(script)
        check(f"{site} bundles target the production API", not bad_bundles,
              ", ".join(bad_bundles) or "no localhost API base in bundles")

    client.close()

    passed = sum(1 for _, ok, _ in results if ok)
    print()
    for name, ok, detail in results:
        print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"   [{detail}]" if detail else ""))
    print(f"\n{passed}/{len(results)} checks passed against {BASE_URL}")
    sys.exit(0 if passed == len(results) else 1)


if __name__ == "__main__":
    main()
