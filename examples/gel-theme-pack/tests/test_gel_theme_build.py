import copy
import hashlib
import json
import re
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "src"))
from build import ROOT, build_site, load_inputs
from connect import BOOT, EXPORTS, connect
from src.gel import contrast, tokens, validate, validate_asset
from src.templates import header, money, page_shell

from cartray.models import PresentationSource
from cartray.presentation import fingerprint_presentation_assets


class GelTests(unittest.TestCase):
    def setUp(self):
        self.gel = json.loads((ROOT / "gel/squirrel.json").read_text())

    def test_optional_cart_cap_is_validated_without_reinterpreting_preview_maximum(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / 'catalogue.json'
            catalogue = json.loads((ROOT / 'content/squirrel.json').read_text())
            original = catalogue['products'][0]['max_quantity']
            for value in (1, 100):
                catalogue['products'][0]['cart_quantity_limit'] = value
                source.write_text(json.dumps(catalogue))
                load_inputs(ROOT / 'gel/squirrel.json', source)
                self.assertEqual(catalogue['products'][0]['max_quantity'], original)
            for value in (0, 101, True, None, 1.5):
                catalogue['products'][0]['cart_quantity_limit'] = value
                source.write_text(json.dumps(catalogue))
                with self.assertRaisesRegex(ValueError, 'cart_quantity_limit'):
                    load_inputs(ROOT / 'gel/squirrel.json', source)

    def test_shared_styles_do_not_include_reference_merchant_assets(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "northline"
            build_site(output, ROOT / "gel/northline.json", ROOT / "content/northline.json", theme="classic")
            css = (output / "theme/base.css").read_text()
            self.assertNotIn("acorn-hero", css)
            self.assertNotIn("Squirrel", css)
            self.assertNotIn("Acorn", css)

    def test_merchant_paths_and_seo_are_rendered_safely(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            catalogue = json.loads((ROOT / "content/squirrel.json").read_text())
            product = catalogue["products"][0]
            product["path"] = "/product/example/"
            product["seo"] = {"title": 'Title <& "', "description": 'Text " <tag>',
                              "canonical_url": "https://shop.example/product/example/",
                              "robots": "noindex,nofollow", "structured_data": {"@type": "Product",
                              "name": "</script><script>alert(1)</script>"}}
            catalogue["category_links"] = [{"path": "/category/policies/templates/", "label": "Templates"}]
            source = tmp / "catalogue.json"
            source.write_text(json.dumps(catalogue))
            output = tmp / "output"
            build_site(output, ROOT / "gel/squirrel.json", source, preview=True)
            page = (output / "product/example/index.html").read_text()
            self.assertIn('<title>Title &lt;&amp; &quot;</title>', page)
            self.assertIn('content="Text &quot; &lt;tag&gt;"', page)
            self.assertIn('rel="canonical" href="https://shop.example/product/example/"', page)
            self.assertIn('content="noindex,nofollow"', page)
            self.assertIn('\\u003c/script\\u003e', page)
            self.assertNotIn('</script><script>alert(1)</script>', page)
            self.assertIn('href="/category/policies/templates/"', page)
            self.assertIn('href="/product/example/"', (output / "shop/index.html").read_text())
            self.assertTrue((output / "products/woodland-planter/index.html").is_file())

    def test_seo_qualification_and_product_route_conflicts(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "catalogue.json"
            catalogue = json.loads((ROOT / "content/squirrel.json").read_text())
            catalogue["seo_qualified"] = True
            source.write_text(json.dumps(catalogue))
            with self.assertRaisesRegex(ValueError, "require metadata"):
                load_inputs(ROOT / "gel/squirrel.json", source)
            catalogue.pop("seo_qualified")
            catalogue["products"][0]["path"] = "/cart/"
            source.write_text(json.dumps(catalogue))
            with self.assertRaises(ValueError):
                load_inputs(ROOT / "gel/squirrel.json", source)
            catalogue["products"][0]["path"] = "/products/WOODLAND-PLANTER/"
            source.write_text(json.dumps(catalogue))
            with self.assertRaisesRegex(ValueError, "conflicting"):
                load_inputs(ROOT / "gel/squirrel.json", source)

    def test_preview_robots_override_approved_indexing(self):
        seo = {"title": "Title", "description": "Description", "canonical_url": "https://example.test/product/p/",
               "robots": "index,follow"}
        result = page_shell(self.gel, "minimal", "/", "product", "Product", "", True, seo=seo)
        self.assertIn('name="robots" content="noindex,nofollow"', result)
        self.assertNotIn('name="robots" content="index,follow"', result)

    def test_explicit_owned_pages_and_custom_catalogue_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            catalogue = json.loads((ROOT / "content/squirrel.json").read_text())
            catalogue["owned_pages"] = {"shop": "/policies-and-templates/"}
            catalogue["catalogue_path"] = "/policies-and-templates/"
            catalogue["seo_qualified"] = True
            def seo(path):
                return {"title": "Title", "canonical_url": "https://example.test" + path,
                        "robots": "index,follow"}
            catalogue["pages_seo"] = {"shop": seo(catalogue["catalogue_path"])}
            for product in catalogue["products"]:
                product["seo"] = seo(f'/products/{product["slug"]}/')
            source = root / "catalogue.json"
            source.write_text(json.dumps(catalogue))
            build_site(root / "site", ROOT / "gel/squirrel.json", source, preview=True)
            self.assertTrue((root / "site/policies-and-templates/index.html").is_file())
            self.assertFalse((root / "site/index.html").exists())
            self.assertFalse((root / "site/help/index.html").exists())
            product = (root / "site/products/acorn-growing-kit/index.html").read_text()
            self.assertIn('href="/policies-and-templates/"', product)
            self.assertNotIn('name="description"', product)
            self.assertIn('name="robots" content="noindex,nofollow"', product)
            catalogue["owned_pages"] = {}
            catalogue["pages_seo"] = {}
            source.write_text(json.dumps(catalogue))
            build_site(root / "product-only", ROOT / "gel/squirrel.json", source, preview=True)
            self.assertFalse((root / "product-only/policies-and-templates/index.html").exists())
            self.assertTrue((root / "product-only/products/acorn-growing-kit/index.html").is_file())
            del catalogue["catalogue_path"]
            source.write_text(json.dumps(catalogue))
            with self.assertRaisesRegex(ValueError, "explicit catalogue path"):
                load_inputs(ROOT / "gel/squirrel.json", source)

    def test_owned_help_route_and_catalogue_collision(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            catalogue = json.loads((ROOT / "content/squirrel.json").read_text())
            catalogue["owned_pages"] = {"home": "/", "shop": "/items/", "help": "/care/"}
            catalogue["catalogue_path"] = "/items/"
            source = root / "catalogue.json"
            source.write_text(json.dumps(catalogue))
            build_site(root / "site", ROOT / "gel/squirrel.json", source)
            self.assertIn('"helpPath": "/care/"', (root / "site/site-config.js").read_text())
            for page in ("index.html", "products/acorn-growing-kit/index.html"):
                html = (root / "site" / page).read_text()
                self.assertIn('href="/care/"', html)
                self.assertNotIn('href="/help/"', html)
            catalogue["owned_pages"] = {"home": "/"}
            source.write_text(json.dumps(catalogue))
            build_site(root / "no-help", ROOT / "gel/squirrel.json", source)
            self.assertIn('"helpPath": null', (root / "no-help/site-config.js").read_text())
            self.assertNotIn('href="/help/"', (root / "no-help/index.html").read_text())
            catalogue["owned_pages"] = {"help": "/items/"}
            source.write_text(json.dumps(catalogue))
            with self.assertRaisesRegex(ValueError, "conflicts with an owned page"):
                load_inputs(ROOT / "gel/squirrel.json", source)

    def test_seo_qualified_catalogue_requires_complete_metadata(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            catalogue = json.loads((ROOT / "content/squirrel.json").read_text())
            catalogue["seo_qualified"] = True
            def seo(path):
                return {"title": "Title", "description": "Description",
                        "canonical_url": "https://example.test" + path, "robots": "index,follow"}
            catalogue["pages_seo"] = {"home": seo("/"), "shop": seo("/shop/"), "help": seo("/help/")}
            for product in catalogue["products"]:
                product["seo"] = seo(f'/products/{product["slug"]}/')
            source = root / "catalogue.json"
            source.write_text(json.dumps(catalogue))
            build_site(root / "site", ROOT / "gel/squirrel.json", source, preview=True)
            output = (root / "site/products/acorn-growing-kit/index.html").read_text()
            self.assertIn('name="robots" content="noindex,nofollow"', output)
            del catalogue["products"][0]["seo"]
            source.write_text(json.dumps(catalogue))
            with self.assertRaisesRegex(ValueError, "products require metadata"):
                load_inputs(ROOT / "gel/squirrel.json", source)

    def test_nonproduct_structured_data_rejected_before_build(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            catalogue = json.loads((ROOT / "content/squirrel.json").read_text())
            catalogue["pages_seo"] = {"shop": {"title": "Shop", "description": "Products",
                "canonical_url": "https://example.test/shop/", "robots": "noindex,nofollow",
                "structured_data": {"@type": "Product", "name": "Kit"}}}
            source = root / "catalogue.json"
            source.write_text(json.dumps(catalogue))
            with self.assertRaisesRegex(ValueError, "product page"):
                build_site(root / "site", ROOT / "gel/squirrel.json", source, preview=True)
            self.assertFalse((root / "site").exists())

    def test_defaults_validate(self):
        self.assertGreater(len(validate(self.gel, ROOT)["contrast"]), 10)

    def test_merchant_header_accepts_only_local_navigation(self):
        output = header(self.gel, "classic", "/", False, nav_links=(("/shop/", "Products"),),
                        header_search=False, cart_count=False)
        self.assertIn('href="/shop/"', output)
        self.assertNotIn('data-cart-count', output)
        with self.assertRaisesRegex(ValueError, "navigation"):
            header(self.gel, "classic", "/", False, nav_links=(("//other.example/", "Products"),))
        with self.assertRaisesRegex(ValueError, "navigation"):
            header(self.gel, "classic", "/", False, nav_links=(("/product/../cart/", "Products"),))

    def test_wordmark_descriptor_matches_schema_limit(self):
        self.gel["identity"]["wordmark_descriptor"] = "x" * 40
        validate(self.gel, ROOT)
        self.gel["identity"]["wordmark_descriptor"] += "x"
        with self.assertRaisesRegex(ValueError, "wordmark_descriptor"):
            validate(self.gel, ROOT)

    def test_reject_unknown(self):
        self.gel["arbitrary_css"] = "body{}"
        with self.assertRaises(ValueError):
            validate(self.gel, ROOT)

    def test_reject_low_contrast(self):
        self.gel["colours"]["text"] = "#EEEEEE"
        with self.assertRaises(ValueError):
            validate(self.gel, ROOT)

    def test_reject_colour_injection(self):
        self.gel["colours"]["brand"] = "red;display:none"
        with self.assertRaises(ValueError):
            validate(self.gel, ROOT)

    def test_reject_font_injection(self):
        self.gel["typography"]["heading"] = "url(https://example.com/font)"
        with self.assertRaises(ValueError):
            validate(self.gel, ROOT)

    def test_theme_does_not_mutate_brand(self):
        before = copy.deepcopy(self.gel)
        for theme in ("minimal", "studio", "classic"):
            tokens(self.gel, theme)
        self.assertEqual(before, self.gel)

    def test_optional_hero(self):
        del self.gel["assets"]["hero"]
        del self.gel["assets"]["hero_alt"]
        validate(self.gel, ROOT)

    def test_hero_caption_is_merchant_supplied(self):
        from src.templates import hero

        self.assertIn("Illustrative imagery.", hero(self.gel, "minimal", "/"))
        self.gel["hero"].pop("image_caption")
        validate(self.gel, ROOT)
        self.assertNotIn("Illustrative imagery.", hero(self.gel, "minimal", "/"))

    def test_contrast_known_values(self):
        self.assertEqual(contrast("#000000", "#FFFFFF"), 21)

    def test_traversal(self):
        with self.assertRaises(ValueError):
            validate_asset(ROOT, "assets/../../secret.svg")

    def test_active_svg_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "assets").mkdir()
            for raw in [
                '<svg xmlns="http://www.w3.org/2000/svg"><script>bad()</script></svg>',
                '<svg xmlns="http://www.w3.org/2000/svg" onload="bad()"/>',
                '<svg xmlns="http://www.w3.org/2000/svg"><foreignObject/></svg>',
                '<!DOCTYPE svg [<!ENTITY foo SYSTEM "file:///etc/passwd">]><svg/>',
            ]:
                (root / "assets/x.svg").write_text(raw)
                with self.assertRaises(ValueError):
                    validate_asset(root, "assets/x.svg")

    def test_deterministic_build(self):
        with tempfile.TemporaryDirectory() as tmp:
            a, b = Path(tmp) / "a", Path(tmp) / "b"
            for path in (a, b):
                build_site(path, ROOT / "gel/squirrel.json", ROOT / "content/squirrel.json", "minimal")

            def hashes(root):
                return {
                    str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
                    for p in root.rglob("*")
                    if p.is_file()
                }

            self.assertEqual(hashes(a), hashes(b))

    def test_gallery_assets_are_validated_hashed_and_selectively_copied(self):
        content = json.loads((ROOT / "content/northline.json").read_text())
        product = content["products"][0]
        extra = "assets/woodland-planter.svg"
        product["images"] = [{"url": product["image"], "alt": "Primary"}, {"url": extra, "alt": "Detail"}]
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "content.json"
            source.write_text(json.dumps(content))
            output = Path(tmp) / "site"
            build_site(output, ROOT / "gel/northline.json", source, "minimal")
            config = (output / "site-config.js").read_text()
            self.assertIn('"alt": "Detail"', config)
            self.assertEqual((output / extra).read_bytes(), (ROOT / extra).read_bytes())
            self.assertFalse((output / "assets/acorn-kit.svg").exists())
            _, _, report = load_inputs(ROOT / "gel/northline.json", source)
            self.assertIn(extra, report["asset_sha256"])

    def test_gallery_rejects_unsafe_duplicate_unordered_or_unbounded_images(self):
        content = json.loads((ROOT / "content/northline.json").read_text())
        product = content["products"][0]
        primary = {"url": product["image"], "alt": "Primary"}
        invalid = [
            [],
            [primary] * 9,
            [primary, primary],
            [{"url": "assets/../secret.svg", "alt": "Unsafe"}],
            [{"url": "https://example.com/image.webp", "alt": "Remote"}],
            [{"url": product["image"], "alt": ""}],
            [{"url": content["products"][1]["image"], "alt": "Wrong primary"}],
        ]
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "content.json"
            for images in invalid:
                with self.subTest(images=images):
                    product["images"] = images
                    source.write_text(json.dumps(content))
                    with self.assertRaises(ValueError):
                        load_inputs(ROOT / "gel/northline.json", source)

    def test_all_pages_have_one_h1_labels_and_local_assets(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "site"
            build_site(path, ROOT / "gel/squirrel.json", ROOT / "content/squirrel.json")
            pages = list(path.rglob("*.html"))
            self.assertEqual(len(pages), 13)
            for page in pages:
                html = page.read_text()
                self.assertEqual(len(re.findall(r"<h1\b", html)), 1, str(page))
                self.assertIn("Skip to content", html)
                self.assertIn("no-referrer", html)
                self.assertNotIn("fonts.googleapis", html)

    def test_existing_output_not_overwritten(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                build_site(Path(tmp), ROOT / "gel/squirrel.json", ROOT / "content/squirrel.json")

    def test_connected_uses_original_exports_and_clients(self):
        # Contract fixture, not a claim that the full upstream repo was run here.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            site = root / "source"
            repo = root / "repo"
            output = root / "connected"
            site.mkdir()
            (repo / "modules/reviews/ui").mkdir(parents=True)
            products = json.loads((ROOT / "content/squirrel.json").read_text())["products"]
            cfg = {
                "productPaths": {p["product_key"]: "/products/" + p["slug"] + "/" for p in products},
                "reviewSubjects": {p["product_key"]: p["review_subject"] for p in products if p["review_subject"]},
                "checkoutEnabled": False,
            }
            (site / "storefront-config.js").write_text("window.CARTRAY_STOREFRONT = " + json.dumps(cfg) + ";")
            core = "\n".join(f"export function {name}() {{}}" for name in EXPORTS) + "\nfunction boot() {}\n" + BOOT
            (site / "app.js").write_text(core)
            (site / "reviews.mjs").write_text("// public reader fixture\n")
            product_assets = site / "assets/products"
            product_assets.mkdir(parents=True)
            collision = product_assets / "acorn-kit-primary.webp"
            authoritative = (ROOT / "assets/products/acorn-planter-primary.webp").read_bytes()
            collision.write_bytes(authoritative)
            fingerprint = fingerprint_presentation_assets(
                (PresentationSource("ACORN-KIT", "Description", "acorn-kit-primary"),), product_assets
            )[0]
            expected_hash = json.loads(fingerprint.asset_hashes_json)["acorn-kit-primary"]
            self.assertNotEqual(authoritative, (ROOT / "assets/products/acorn-kit-primary.webp").read_bytes())
            for name in ("reviews.js", "manage.js"):
                (repo / "modules/reviews/ui" / name).write_text("// native fixture " + name + "\n")
            connect(site, repo, output, ROOT / "gel/squirrel.json", ROOT / "content/squirrel.json", "classic")
            self.assertIn((ROOT.parent / "acorn-store/gel-acorn.css").read_text(),
                          (output / "theme/base.css").read_text())
            self.assertEqual(
                hashlib.sha256((output / "assets/products/acorn-kit-primary.webp").read_bytes()).hexdigest(),
                expected_hash,
            )
            resolved = json.loads((output / "gel.resolved.json").read_text())
            self.assertEqual(
                resolved["validation"]["asset_sha256"]["assets/products/acorn-kit-primary.webp"], expected_hash
            )
            receipt = json.loads((output / "build-receipt.json").read_text())
            self.assertEqual(receipt["files"]["assets/products/acorn-kit-primary.webp"], expected_hash)
            self.assertEqual(core, (output / "theme/core-storefront.js").read_text())
            self.assertIn('data-cartray-presenter="gel"', (output / "index.html").read_text())
            self.assertEqual((site / "app.js").read_text(), core)
            self.assertEqual(
                (output / "theme/native-reviews.js").read_bytes(), (repo / "modules/reviews/ui/reviews.js").read_bytes()
            )
            self.assertFalse((output / "theme/demo-adapter.mjs").exists())
            self.assertFalse((output / "checkout-preview").exists())
            self.assertFalse((output / "inbox").exists())
            self.assertIn("/storefront-config.js", (output / "index.html").read_text())
            self.assertIn("Price loading", (output / "products/acorn-growing-kit/index.html").read_text())
            for name in ("checkoutRecoveryMessage", "checkoutNeedsStoreHelp", "repairCheckoutAssistance"):
                with self.subTest(missing_assistance_export=name):
                    (site / "app.js").write_text(core.replace(f"export function {name}() {{}}", ""))
                    incompatible = root / ("missing-" + name)
                    with self.assertRaisesRegex(ValueError, "presenter ABI changed: " + name):
                        connect(site, repo, incompatible, ROOT / "gel/squirrel.json",
                                ROOT / "content/squirrel.json", "classic")
                    self.assertFalse(incompatible.exists())


class CurrencyTests(unittest.TestCase):
    def test_static_preview_prices_identify_the_actual_currency(self):
        self.assertEqual(money({"amount_minor": 2400, "currency": "EUR"}), "€24.00")
        self.assertEqual(money({"amount_minor": 2400, "currency": "GBP"}), "£24.00")
        self.assertEqual(money({"amount_minor": 0, "currency": "EUR"}), "Free")
        self.assertEqual(money({"amount_minor": 2400, "currency": "CHF"}), "CHF 24.00")


if __name__ == "__main__":
    unittest.main()
