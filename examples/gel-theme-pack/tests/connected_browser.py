#!/usr/bin/env python3
"""HTTP browser qualification of the real adapter and native clients using explicit test API fixtures.

This verifies presenter integration, not hosted Stripe, eligibility or email delivery.
"""

import argparse
import json
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--origin", default="http://127.0.0.1:4174")
    parser.add_argument("--engines", default="chromium,webkit,firefox")
    parser.add_argument("--label", choices=("minimal", "studio", "classic", "northline-classic"))
    parser.add_argument("--evidence-dir", type=Path)
    args = parser.parse_args()
    checks = []
    completed_engines = []
    prefix = f"{args.label}-" if args.label else ""
    evidence_root = args.evidence_dir or ROOT
    (evidence_root / "evidence").mkdir(parents=True, exist_ok=True)
    results = evidence_root / (
        f"evidence/connected-browser-{args.label}.json" if args.label else "evidence/connected-browser-results.json"
    )
    shots = evidence_root / "screenshots"
    shots.mkdir(exist_ok=True)

    def check(name, result):
        checks.append({"name": name, "passed": bool(result)})
        assert result, name

    def check_receipt_only_email_retry(browser, engine):
        context = browser.new_context(viewport={"width": 390, "height": 844}, reduced_motion="reduce")
        try:
            context.add_init_script("Object.defineProperty(window,'localStorage',{value:null,configurable:true})")

            def checkout_config(route):
                response = route.fetch()
                route.fulfill(response=response, body=response.text() +
                    "\nObject.assign(window.CARTRAY_STOREFRONT,"
                    "{checkoutEnabled:true,checkoutEmailRequired:true});")

            def observe_adapter(route):
                response = route.fetch()
                source = response.text()
                declaration = "export async function createAdapter(config)"
                check(engine + " receipt fixture observes the real adapter", source.count(declaration) == 1)
                # Seed the synthetic cart before real boot renders it. Only observe subsequent UI calls.
                source = source.replace(declaration, "async function observedAdapter(config)", 1)
                source += """
export async function createAdapter(config){
  const adapter=await observedAdapter(config);
  adapter.add(adapter.products[0].product_key);
  const probe=window.__receiptProbe={calls:[],failures:[]};
  probe.state=()=>({cart:adapter.getCart(),pending:adapter.attemptPending,
    recovery:adapter.cartRecoveryPending,locked:adapter.checkoutLocked});
  const checkout=adapter.checkout.bind(adapter);
  adapter.checkout=async(options)=>{
    probe.calls.push({...options});
    try{return await checkout(options);}
    catch(error){probe.failures.push({id:error.attemptRequestId,receiptOnly:error.receiptOnlyAvailable,
      code:error.checkoutCode,storageRecovery:error.storageRecoveryRequired});throw error;}
  };
  return adapter;
}
"""
                route.fulfill(response=response, body=source)

            context.route("**/storefront-config.js", checkout_config)
            context.route("**/cartray-adapter.mjs", observe_adapter)
            posts = []
            submitted_probes = []

            def checkout_response(route):
                check(engine + " receipt fixture uses checkout POST", route.request.method == "POST")
                posts.append(route.request.post_data_json)
                submitted_probes.append(page.evaluate("({calls:window.__receiptProbe.calls,"
                    "failures:window.__receiptProbe.failures,state:window.__receiptProbe.state()})"))
                if len(posts) == 1:
                    route.fulfill(status=400, json={"code": "email_admission"})
                else:
                    route.fulfill(status=201, json={"session_id": "cs_test_receipt_retry",
                        "checkout_url": args.origin + "/fixture-checkout-complete/"})

            context.route("**/checkout", checkout_response)
            context.route("**/fixture-checkout-complete/", lambda route: route.fulfill(
                status=200, content_type="text/html", body="<h1>Fixture checkout handoff</h1>"))
            page = context.new_page()
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.goto(args.origin + "/cart/")
            page.wait_for_selector(".cart-line")
            initial = page.evaluate("window.__receiptProbe.state()")
            check(engine + " receipt fixture seeds exactly one real cart item",
                  len(initial["cart"]) == 1 and initial["cart"][0]["quantity"] == 1)
            expected_items = [{"product_key": initial["cart"][0]["product_key"], "quantity": 1}]
            check(engine + " receipt fixture has literal-null storage", page.evaluate("localStorage===null"))
            email = page.locator('input[name="email"]')
            email.fill("denied@example.test")
            dialogs = []

            def check_email_not_persisted(stage):
                surfaces = page.evaluate("({url:decodeURIComponent(location.href),"
                    "storage:JSON.stringify(Object.entries(sessionStorage))})")
                check(engine + " receipt email is not persisted " + stage,
                      all(email not in value for email in ("denied@example.test", "allowed@example.test")
                          for value in surfaces.values()))

            def confirm_receipt(dialog):
                check(engine + " receipt confirmation precedes each POST", len(posts) == len(dialogs) - 1)
                check(engine + " receipt confirmation is explicit",
                      dialog.type == "confirm" and "receipt-only checkout" in dialog.message)
                dialog.accept()

            # Declining consent must leave the cart intact and send nothing.
            def decline_receipt(dialog):
                dialogs.append(dialog.message)
                check(engine + " declined receipt choice precedes any POST", not posts)
                dialog.dismiss()

            page.once("dialog", decline_receipt)
            page.locator("#checkout").click()
            page.wait_for_function("window.__receiptProbe.failures.length===1&&!document.querySelector('#checkout').disabled")
            check(engine + " declined receipt choice retains cart without submission",
                  not posts and page.evaluate("window.__receiptProbe.state().cart") == initial["cart"])

            def accept_receipt(dialog):
                # The first dialog was declined; accepted dialogs correspond to POSTs one and two.
                confirm_receipt(dialog)
                dialogs.append(dialog.message)

            page.on("dialog", accept_receipt)
            page.locator("#checkout").click()
            page.wait_for_function("document.querySelector('#message').textContent.includes('This email address')")
            probe = page.evaluate("({calls:window.__receiptProbe.calls,failures:window.__receiptProbe.failures,"
                                  "state:window.__receiptProbe.state()})")
            check(engine + " receipt choice forwards the originating request ID",
                  probe["calls"][2]["receiptOnly"] is True
                  and probe["failures"][1]["receiptOnly"] is True
                  and probe["calls"][2]["expectedAttemptId"] == probe["failures"][1]["id"]
                  == posts[0]["checkout_request_id"])
            check(engine + " typed receipt email rejection retains editable cart",
                  len(posts) == 1
                  and probe["state"] == {**initial, "pending": False, "recovery": False, "locked": False}
                  and email.is_enabled() and page.locator("#checkout").is_enabled()
                  and page.locator('[data-remove]').first.is_enabled())
            message = page.locator("#message").inner_text()
            check(engine + " receipt rejection has accurate guidance",
                  "Check the address and try again" in message
                  and not any(word in message.lower() for word in ("restore", "resume", "confirmed", "saved", "paid"))
                  and probe["failures"][-1]["code"] == "email_admission"
                  and not probe["failures"][-1].get("storageRecovery"))
            check_email_not_persisted("after refusal")
            page.screenshot(path=str(shots / f"connected-{prefix}{engine}-receipt-email-rejected.png"), full_page=True)
            email.fill("allowed@example.test")
            # Cross an event-loop boundary after editing: neither refusal nor editing may auto-submit.
            page.evaluate("()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)))")
            check(engine + " corrected receipt email awaits explicit checkout", len(posts) == 1)
            with page.expect_navigation(url=args.origin + "/fixture-checkout-complete/"):
                page.locator("#checkout").click()
            retried = submitted_probes[1]
            check(engine + " corrected receipt choice forwards its own prepared request ID",
                  retried["calls"][-1]["receiptOnly"] is True
                  and retried["failures"][-1]["receiptOnly"] is True
                  and retried["calls"][-1]["expectedAttemptId"] == retried["failures"][-1]["id"]
                  == posts[1]["checkout_request_id"] != posts[0]["checkout_request_id"])
            check(engine + " corrected receipt retry preserves cart payload",
                  len(posts) == 2 and posts[0]["items"] == posts[1]["items"] == expected_items
                  and posts[0]["email"] == "denied@example.test" and posts[1]["email"] == "allowed@example.test"
                  and all("browser_challenge" not in body for body in posts))
            check_email_not_persisted("after handoff")
            check(engine + " receipt retry required all three explicit choices", len(dialogs) == 3)
            check(engine + " receipt retry has no script errors", not errors)
        finally:
            context.close()

    def check_assistance_repair(browser, engine):
        context = browser.new_context(viewport={"width": 390, "height": 844}, reduced_motion="reduce")
        try:
            context.add_init_script("""(()=>{
              const read=Storage.prototype.getItem,write=Storage.prototype.setItem;
              const fault=window.__checkoutGuidanceFault={writes:true,reads:false,submitted:null,key:null};
              const isAttempt=key=>String(key).startsWith('cartray.browser-attempt.v1:');
              Storage.prototype.getItem=function(key){
                if(fault.reads&&isAttempt(key))throw new Error('Fixture attempt read unavailable');
                return read.call(this,key);
              };
              Storage.prototype.setItem=function(key,value){
                if(fault.writes&&isAttempt(key)&&JSON.parse(value).recovery){
                  fault.key=key;fault.submitted=read.call(this,key);fault.reads=true;
                  throw new Error('Fixture guidance write unavailable');
                }
                return write.call(this,key,value);
              };
            })()""")

            def checkout_config(route):
                response = route.fetch()
                route.fulfill(response=response, body=response.text() +
                    "\nObject.assign(window.CARTRAY_STOREFRONT,"
                    "{checkoutEnabled:true,checkoutEmailRequired:false});")

            context.route("**/storefront-config.js", checkout_config)
            posts = []
            help_recovery = {"code": "checkout_outcome_unresolved", "attempt_state": "prepared",
                             "preserve_attempt": True, "retryable": False}

            def checkout_refused(route):
                check(engine + " assistance fixture uses checkout POST", route.request.method == "POST")
                posts.append(route.request.post_data_json)
                route.fulfill(status=409, json=help_recovery)

            context.route("**/checkout", checkout_refused)
            page = context.new_page()
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.goto(args.origin + "/")
            page.wait_for_selector(".product-card")
            page.locator('[data-add]').first.click()
            page.goto(args.origin + "/cart/")
            page.wait_for_selector(".cart-line")
            page.locator("#checkout").click()
            save = page.get_by_role("button", name="Save checkout status", exact=True)
            save.wait_for(state="visible")
            page.wait_for_function("document.querySelector('#message').textContent.includes('Contact the store')")
            check(engine + " failed guidance keeps checkout disabled", page.locator("#checkout").is_disabled())
            check(engine + " failed guidance has no Resume action",
                  "Resume" not in page.locator("#checkout").inner_text())
            submitted = page.evaluate("window.__checkoutGuidanceFault.submitted")
            record = json.loads(submitted)
            check(engine + " guidance failure preserves submitted request",
                  record["phase"] == "submitted" and "recovery" not in record
                  and len(posts) == 1 and record["payload"] == posts[0])
            page.screenshot(path=str(shots / f"connected-{prefix}{engine}-guidance-save-failed.png"), full_page=True)

            page.evaluate("""()=>{
              window.__checkoutGuidanceFault.localStorageDescriptor=
                Object.getOwnPropertyDescriptor(window,'localStorage');
              Object.defineProperty(window,'localStorage',{configurable:true,
                get(){throw new Error('Fixture localStorage property denied');}});
            }""")
            save.click()
            page.wait_for_function("""()=>document.querySelector('#message').textContent
              .includes('Checkout status could not be verified')&&
              !document.querySelector('#save-checkout-status').disabled""")
            denied_message = page.locator("#message").inner_text()
            check(engine + " denied storage getter retains contact guidance",
                  "Contact the store" in denied_message
                  and "resume" not in denied_message.lower() and "saved" not in denied_message.lower())
            check(engine + " denied storage getter keeps local save and frozen checkout",
                  save.is_visible() and save.is_enabled() and page.locator("#checkout").is_disabled()
                  and "Resume" not in page.locator("#content").inner_text() and len(posts) == 1)
            page.screenshot(path=str(shots / f"connected-{prefix}{engine}-guidance-getter-denied.png"),
                            full_page=True)

            # Restore storage only. The rendered button, not a direct client call, performs repair.
            page.evaluate("""()=>{
              const fault=window.__checkoutGuidanceFault;
              if(fault.localStorageDescriptor)Object.defineProperty(window,'localStorage',fault.localStorageDescriptor);
              else delete window.localStorage;
              Object.assign(fault,{writes:false,reads:false});
            }""")
            key = page.evaluate("window.__checkoutGuidanceFault.key")
            check(engine + " fault did not replace submitted storage",
                  page.evaluate("key=>localStorage.getItem(key)", key) == submitted)
            save.click()
            page.wait_for_function("document.querySelector('#message').textContent.includes('Checkout status saved')")
            save.wait_for(state="hidden")
            repaired = page.evaluate("key=>localStorage.getItem(key)", key)
            check(engine + " UI repair writes guidance only",
                  json.loads(repaired) == {**record, "recovery": help_recovery})
            check(engine + " UI repair sends no extra POST", len(posts) == 1)
            page.screenshot(path=str(shots / f"connected-{prefix}{engine}-guidance-saved.png"), full_page=True)

            page.reload()
            page.wait_for_selector("#checkout")
            page.wait_for_function("document.querySelector('#message').textContent.includes('Contact the store')")
            check(engine + " reload retains disabled assistance",
                  page.locator("#checkout").is_disabled()
                  and "Checkout needs assistance" in page.locator("#checkout").inner_text())
            check(engine + " reload offers neither Resume nor guidance save",
                  "Resume" not in page.locator("#content").inner_text()
                  and page.get_by_role("button", name="Save checkout status", exact=True).count() == 0)
            check(engine + " reload preserves repaired bytes and single POST",
                  page.evaluate("key=>localStorage.getItem(key)", key) == repaired and len(posts) == 1)
            page.screenshot(path=str(shots / f"connected-{prefix}{engine}-guidance-reloaded.png"), full_page=True)

            malformed_legacy = '{malformed-legacy-attempt'
            page.evaluate("value=>localStorage.setItem('cartray.checkout-attempt.v1',value)", malformed_legacy)
            page.reload()
            page.wait_for_selector("#checkout")
            page.wait_for_function("document.querySelector('#message').textContent.includes('Contact the store')")
            check(engine + " malformed legacy key retains frozen assistance on cart reload",
                  page.locator("#checkout").is_disabled()
                  and "Checkout needs assistance" in page.locator("#checkout").inner_text()
                  and "resume" not in page.locator("#content").inner_text().lower()
                  and len(posts) == 1)
            check(engine + " malformed legacy reload does not replace either record",
                  page.evaluate("key=>localStorage.getItem(key)", key) == repaired
                  and page.evaluate("localStorage.getItem('cartray.checkout-attempt.v1')") == malformed_legacy)
            page.screenshot(path=str(shots / f"connected-{prefix}{engine}-guidance-legacy-malformed.png"),
                            full_page=True)

            page.goto(args.origin + "/purchase-return/?checkout=cancelled")
            page.wait_for_selector('[data-cr-state="cancelled"]')
            check(engine + " malformed legacy cancelled return retains contact guidance without Resume",
                  "Contact the store" in page.locator(".cr-checkout-message").inner_text()
                  and "resume" not in page.locator("#content").inner_text().lower()
                  and len(posts) == 1)
            check(engine + " cancelled return preserves both attempt records",
                  page.evaluate("key=>localStorage.getItem(key)", key) == repaired
                  and page.evaluate("localStorage.getItem('cartray.checkout-attempt.v1')") == malformed_legacy)
            check(engine + " assistance UI has no script errors", not errors)
            page.screenshot(path=str(shots / f"connected-{prefix}{engine}-guidance-legacy-cancelled.png"),
                            full_page=True)
        finally:
            context.close()

    with sync_playwright() as p:
        for engine in args.engines.split(","):
            print("Checking " + engine, flush=True)
            browser = getattr(p, engine).launch(headless=True, timeout=15000)
            try:
                context = browser.new_context(viewport={"width": 390, "height": 844}, reduced_motion="reduce")
                context.add_init_script("window.CARTRAY_REVIEWS_UI={contactPath:'/contact-us/'}")
                page = context.new_page()
                errors = []
                page.on("pageerror", lambda error: errors.append(str(error)))
                page.goto(args.origin + "/")
                page.wait_for_selector(".product-card")
                check(
                    engine + " unique generated page title",
                    page.title() == page.locator("body").get_attribute("data-page-title"),
                )
                for label, width, height in [("desktop", 1440, 1000), ("tablet", 768, 1024), ("mobile", 390, 844)]:
                    page.set_viewport_size({"width": width, "height": height})
                    check(
                        engine + " connected " + label + " reflow",
                        page.evaluate("document.documentElement.scrollWidth<=innerWidth+1"),
                    )
                    page.screenshot(path=str(shots / f"connected-{prefix}{engine}-home-{label}.png"), full_page=True)
                check(
                    engine + " real adapter has no demo module",
                    not page.evaluate(
                        "performance.getEntriesByType('resource').some(x=>x.name.includes('demo-adapter'))"
                    ),
                )
                check(engine + " mobile reflow", page.evaluate("document.documentElement.scrollWidth<=innerWidth+1"))
                check(
                    engine + " reduced motion",
                    page.evaluate("getComputedStyle(document.documentElement).scrollBehavior") == "auto",
                )
                keys = page.evaluate("Object.keys(window.CARTRAY_STOREFRONT.productPaths)")[:2]
                names = [page.locator(f'[data-key="{key}"] h3').inner_text() for key in keys]
                for key in keys:
                    page.locator(f'[data-add="{key}"]').click()
                page.goto(args.origin + "/cart/")
                page.wait_for_selector(".cart-line")
                check(
                    engine + " authoritative quantity maximum",
                    page.locator('[data-quantity-fixed]').count() == 2
                    and page.locator('[data-quantity]').count() == 0,
                )
                page.evaluate("window.CARTRAY_THEME.gel.identity.currency='USD'")
                page.locator('[data-remove]').first.click()
                check(engine + " quantity removal", page.locator("[data-cart-count]").inner_text() == "1")

                expected_subtotal = page.evaluate(
                    """key=>{const p=window.CARTRAY_STOREFRONT.previewCatalogue.products.find(p=>p.product_key===key);
                    return new Intl.NumberFormat(window.CARTRAY_THEME.gel.identity.locale,
                    {style:'currency',currency:p.currency}).format(p.amount_minor/100)}""",
                    keys[1],
                )
                check(
                    engine + " subtotal uses authoritative currency",
                    page.locator(".order-summary .total").inner_text().strip().endswith(expected_subtotal),
                )
                page.screenshot(path=str(shots / f"connected-{prefix}{engine}-cart-mobile.png"), full_page=True)
                check(engine + " checkout disabled by merchant config", page.locator("#checkout").is_disabled())
                check(
                    engine + " reviews invitation disabled by merchant config",
                    page.locator("#review-invitation-opt-in").count() == 0,
                )
                wording = "I'm happy to receive invitations to review products I purchase."

                def enable_review_permission(route):
                    response = route.fetch()
                    extra = {
                        "checkoutEnabled": True,
                        "reviewInvitationsEnabled": True,
                        "reviewInvitationDefaultChecked": True,
                        "reviewInvitationWordingVersion": "review-invitation-v3",
                        "reviewInvitationWording": wording,
                    }
                    route.fulfill(
                        response=response,
                        body=response.text() + "\nObject.assign(window.CARTRAY_STOREFRONT," + json.dumps(extra) + ");",
                    )

                page.route("**/storefront-config.js", enable_review_permission)
                page.reload()
                choice = page.get_by_role("checkbox", name=wording)
                choice.wait_for()
                check(engine + " general review disclosure defaults checked", choice.is_checked())
                choice.focus()
                choice.press("Space")
                check(
                    engine + " keyboard review opt-out leaves checkout available",
                    not choice.is_checked() and page.locator("#checkout").is_enabled(),
                )
                choice.press("Space")
                check(engine + " keyboard review permission can be restored", choice.is_checked())
                page.screenshot(path=str(shots / f"connected-{prefix}{engine}-permission-mobile.png"), full_page=True)
                page.unroute("**/storefront-config.js", enable_review_permission)
                shop_wording = "I'm happy to receive invitations to review this shop and the products I purchase."

                def enable_store_permission(route):
                    response = route.fetch()
                    extra = {"checkoutEnabled": True, "reviewInvitationsEnabled": True,
                             "reviewInvitationDefaultChecked": False,
                             "reviewInvitationWordingVersion": "review-invitation-v4",
                             "reviewInvitationWording": shop_wording}
                    route.fulfill(response=response,
                                  body=response.text() + "\nObject.assign(window.CARTRAY_STOREFRONT,"
                                  + json.dumps(extra) + ");")

                page.route("**/storefront-config.js", enable_store_permission)
                page.reload()
                shop_choice = page.get_by_role("checkbox", name=shop_wording)
                shop_choice.wait_for()
                check(engine + " shop and product invitation defaults unchecked", not shop_choice.is_checked())
                shop_choice.focus()
                shop_choice.press("Space")
                check(engine + " keyboard shop invitation opt-in", shop_choice.is_checked())
                shop_choice.press("Space")
                check(engine + " declined shop invitation leaves checkout available",
                      not shop_choice.is_checked() and page.locator("#checkout").is_enabled())
                page.screenshot(path=str(shots / f"connected-{prefix}{engine}-store-permission-mobile.png"),
                                full_page=True)
                page.unroute("**/storefront-config.js", enable_store_permission)
                requests = []
                attempts = []

                def api(route):
                    request = route.request
                    requests.append(request.url)
                    data = request.post_data_json or {}
                    if request.url.endswith("/invitation"):
                        route.fulfill(
                            json={
                                "store_name": "Test store",
                                "draft_scope": "test-scope",
                                "subjects": [
                                    {"subject_id": "kit", "public_name": names[0], "progress": "available"},
                                    {"subject_id": "planter", "public_name": names[1], "progress": "available"},
                                ],
                            }
                        )
                    elif request.url.endswith("/contributions"):
                        attempts.append((request.headers.get("idempotency-key"), data))
                        route.fulfill(status=503, json={"error": "unavailable"})
                    elif request.url.endswith("/read"):
                        route.fulfill(
                            json={
                                "rating": 4,
                                "body": "Good planter",
                                "title": "Nice",
                                "author": "Test",
                                "revision_id": "revision-1",
                            }
                        )
                    else:
                        route.fulfill(json={})

                page.route("**/reviews/v1/**", api)
                token = "a" * 64
                page.goto(args.origin + "/review/#invitation=" + token)
                page.wait_for_selector("[data-product-chooser]")
                check(
                    engine + " native ready semantic state",
                    page.locator("#content").get_attribute("data-cr-state") == "ready",
                )
                check(
                    engine + " native field and action groups",
                    page.locator(".cr-field").count() >= 4 and page.locator(".cr-actions").count() == 2,
                )
                for label, width in [("desktop", 1440), ("mobile", 390), ("narrow", 320)]:
                    page.set_viewport_size({"width": width, "height": 900})
                    check(
                        engine + " native form " + label + " reflow",
                        page.evaluate("document.documentElement.scrollWidth<=innerWidth+1"),
                    )
                    page.screenshot(path=str(shots / f"connected-{prefix}{engine}-review-{label}.png"), full_page=True)
                check(engine + " two-product native choice", page.locator("[data-product-chooser] button").count() == 2)
                form = page.locator("#content > form:visible")
                form.locator('input[name="rating-stars"][value="5"]').check()
                check(
                    engine + " stars update native select", form.locator('select[name="rating"]').input_value() == "5"
                )
                with page.expect_response(lambda response: response.url.endswith("/reviews/v1/contributions")):
                    form.locator('button[type="submit"]').click()
                page.wait_for_function("document.querySelector('#message').textContent.includes(\"couldn't submit\")")
                with page.expect_response(lambda response: response.url.endswith("/reviews/v1/contributions")):
                    form.locator('button[type="submit"]').click()
                check(
                    engine + " lost acknowledgement stable retry key",
                    len(attempts) == 2 and attempts[0][0] == attempts[1][0] and attempts[0][0],
                )
                check(
                    engine + " rating-only native payload",
                    attempts[0][1]["rating"] == 5 and attempts[0][1]["body"] == "",
                )
                check(
                    engine + " capability absent from theme storage",
                    page.evaluate("token=>!JSON.stringify({...localStorage,...sessionStorage}).includes(token)", token),
                )
                page.locator("[data-product-chooser] button").nth(1).click()
                check(
                    engine + " second purchased product chosen",
                    names[1] in page.locator("#content > form:visible").inner_text(),
                )
                form = page.locator("#content > form:visible")
                form.locator("textarea").fill("Lovely planter")
                with page.expect_response(lambda response: response.url.endswith("/reviews/v1/contributions")):
                    form.locator('button[type="submit"]').click()
                check(
                    engine + " comment-only native payload",
                    attempts[-1][1]["rating"] is None and attempts[-1][1]["body"] == "Lovely planter",
                )
                check(engine + " review independent of catalogue", not any("/catalogue" in url for url in requests))
                def long_management_page():
                    # Keep a long footer after the form disappears, reproducing a merchant page.
                    page.evaluate("""()=>{
                      const form=document.querySelector('#content > form');
                      form.style.minHeight='1600px';form.style.display='flex';form.style.flexDirection='column';
                      form.querySelector('.cr-actions').style.marginTop='auto';
                      const footer=document.createElement('footer');footer.style.height='1800px';
                      footer.textContent='Merchant footer';document.body.append(footer);
                    }""")

                def result_is_visible():
                    return page.evaluate("""()=>{
                      const message=document.querySelector('#message'), box=message.getBoundingClientRect();
                      return document.activeElement===message && box.top>=0 && box.bottom<=innerHeight;
                    }""")

                page.set_viewport_size({"width": 390, "height": 844})
                page.goto(args.origin + "/review/manage.html#review=" + token + "&token=" + "b" * 64)
                page.wait_for_selector('input[name="rating-stars"]')
                long_management_page()
                page.get_by_role("button", name="Withdraw review", exact=True).first.click()
                check(engine + " native dialog visible", page.locator("dialog").is_visible())
                check(
                    engine + " destructive/secondary dialog hooks",
                    page.locator("[data-dialog-cancel].cr-button--secondary").count() == 1
                    and page.locator("[data-dialog-confirm].cr-button--danger").count() == 1,
                )
                page.screenshot(path=str(shots / f"connected-{prefix}{engine}-withdraw-dialog.png"), full_page=True)
                page.keyboard.press("Escape")
                # The dialog close event restores focus in a separate browser task.
                # Await the required state rather than racing an immediate evaluation.
                page.wait_for_function("""()=>!document.querySelector('#confirm-dialog').open &&
                    document.activeElement===document.querySelector('[data-cr-action="withdraw"]')""", timeout=2000)
                check(
                    engine + " dialog escape restores focus",
                    page.evaluate("document.activeElement.textContent==='Withdraw review'"),
                )
                page.get_by_role("button", name="Withdraw review", exact=True).first.click()
                page.locator("[data-dialog-confirm]").click()
                page.wait_for_function("document.querySelector('#message').textContent.includes('has been withdrawn')")
                check(engine + " native withdrawal", not page.locator("#content > form").count())
                check(engine + " mobile withdrawal result focused and visible", result_is_visible())
                page.screenshot(path=str(shots / f"connected-{prefix}{engine}-withdraw-result-mobile.png"))
                for action, width in [("edit", 390), ("edit", 320), ("edit", 1440), ("withdraw", 320)]:
                    page.set_viewport_size({"width": width, "height": 844})
                    reads_before = sum(url.endswith('/read') for url in requests)
                    page.goto('about:blank')  # One fresh document; do not interrupt a second load with reload().
                    page.goto(args.origin + "/review/manage.html#review=" + token + "&token=" + "b" * 64)
                    page.wait_for_selector('input[name="rating-stars"]')
                    check(engine + " one management read per fixture " + action + str(width),
                          sum(url.endswith('/read') for url in requests) == reads_before + 1)
                    long_management_page()
                    if action == "edit":
                        page.locator('[data-cr-action=edit]').click()
                    else:
                        page.locator('[data-cr-action=withdraw]').click()
                        page.locator('[data-dialog-confirm]').click()
                    state = "submitted" if action == "edit" else "withdrawn"
                    page.wait_for_function(
                        "state=>document.querySelector('#content').dataset.crState===state", arg=state
                    )
                    check(engine + " " + action + " result focused and visible " + str(width), result_is_visible())
                page.set_viewport_size({"width": 390, "height": 844})
                page.goto(args.origin + "/review/#invitation=invalid")
                page.wait_for_function("document.querySelector('#message').textContent.includes('unavailable')")
                check(engine + " invalid invitation rejected", page.locator("#content form").count() == 0)
                for suffix in ["/review/", "/review/manage.html"]:
                    page.goto(args.origin + suffix)
                    page.wait_for_function("document.querySelector('#content').dataset.crState==='invalid'")
                    check(
                        engine + " terminal loading cleared " + suffix,
                        "loading" not in page.locator("#content").inner_text().lower(),
                    )
                page.goto(args.origin + "/review/#invitation=" + token)
                page.wait_for_selector("#content form")
                page.route("**/reviews/v1/invitation", lambda route: route.abort())
                page.reload()
                page.wait_for_selector("[data-cr-action=retry]")
                check(
                    engine + " network failure settles loading",
                    page.locator("#content").get_attribute("aria-busy") == "false",
                )
                page.unroute("**/reviews/v1/invitation")
                check(
                    engine + " safe merchant contact action",
                    page.get_by_role("link", name="Contact the store").get_attribute("href") == "/contact-us/",
                )
                for mode, pattern, suffix, value in [
                    (
                        "review",
                        "**/reviews/v1/invitation",
                        "/review/#invitation=" + token,
                        {
                            "store_name": "Test store",
                            "draft_scope": "retry-test",
                            "subjects": [{"subject_id": "kit", "public_name": "Product", "progress": "available"}],
                        },
                    ),
                    (
                        "manage",
                        "**/reviews/v1/manage/*/read",
                        "/review/manage.html#review=" + token + "&token=" + "b" * 64,
                        {"rating": 4, "body": "Existing text", "author": "Test", "revision_id": "revision-1"},
                    ),
                ]:
                    page.goto('about:blank')
                    pending = []
                    page.route(pattern, lambda route: pending.append(route))
                    page.goto(args.origin + suffix)
                    page.wait_for_function("document.querySelector('#content').dataset.crState==='loading'")
                    page.evaluate("document.readyState")
                    assert len(pending) == 1
                    pending[0].fulfill(status=503, json={"error": "unavailable"})
                    page.wait_for_selector("[data-cr-action=retry]")
                    with page.expect_request(
                        lambda request: request.url.endswith("/invitation") or request.url.endswith("/read")
                    ):
                        page.evaluate("let b=document.querySelector('[data-cr-action=retry]');b.click();b.click()")
                    check(
                        engine + " retry synchronously disabled " + mode,
                        page.locator("[data-cr-action=retry]").is_disabled(),
                    )
                    assert len(pending) == 2
                    with page.expect_request(
                        lambda request: request.url.endswith("/invitation") or request.url.endswith("/read")
                    ):
                        page.evaluate(
                            "document.querySelector('[data-cr-action=retry]').dispatchEvent(new Event('click'))"
                        )
                    page.evaluate("document.readyState")
                    assert len(pending) == 3
                    pending[2].fulfill(json=value)
                    page.wait_for_selector("#content textarea")
                    page.locator("#content textarea").fill("Keep this new draft")
                    with page.expect_request_finished(lambda request: request == pending[1].request):
                        pending[1].fulfill(status=503, json={"error": "late failure"})
                    page.evaluate("document.readyState")
                    check(
                        engine + " late retry cannot erase edited form " + mode,
                        page.locator("#content textarea").input_value() == "Keep this new draft",
                    )
                    page.unroute(pattern)
                # Explicit client-policy fixture: backend max3, download cap1, consulting uncapped.
                def policy_source(route):
                    response = route.fetch()
                    route.fulfill(response=response, body=response.text() +
                        "\n{const keys=" + json.dumps(keys) + ";"
                        "for(const p of window.CARTRAY_STOREFRONT.previewCatalogue.products)"
                        "if(keys.includes(p.product_key))p.max_quantity=3;}")

                def policy_theme(route):
                    response = route.fetch()
                    route.fulfill(response=response, body=response.text() +
                        "\n{const keys=" + json.dumps(keys) + ";"
                        "for(const p of window.CARTRAY_THEME.catalogue.products){"
                        "if(p.product_key===keys[0])p.cart_quantity_limit=1;"
                        "if(p.product_key===keys[1])delete p.cart_quantity_limit;}}")

                page.route("**/storefront-config.js", policy_source)
                page.route("**/site-config.js", policy_theme)
                page.evaluate("localStorage.clear()")
                page.goto(args.origin + "/")
                page.wait_for_selector('.product-card')
                page.locator(f'[data-add="{keys[0]}"]').click()
                page.locator(f'[data-add="{keys[0]}"]').click()
                page.locator(f'[data-add="{keys[1]}"]').click()
                page.goto(args.origin + "/cart/")
                page.wait_for_selector('.cart-line')
                download = page.locator('.cart-line').filter(has=page.locator(f'[data-remove="{keys[0]}"]'))
                consulting = page.locator('.cart-line').filter(has=page.locator(f'[data-remove="{keys[1]}"]'))
                check(engine + " download presentation cap hides stepper",
                      download.locator('[data-quantity]').count() == 0)
                check(engine + " repeated download add stays one",
                      download.locator('[data-quantity-fixed]').inner_text() == 'Quantity: 1')
                plus = consulting.locator('[data-step="1"]')
                plus.focus()
                plus.press('Enter')
                consulting.locator('[data-step="1"]').click()
                check(engine + " uncapped consulting retains authoritative stepper",
                      consulting.locator('output').inner_text() == '3'
                      and consulting.locator('[data-step="1"]').is_disabled())
                page.screenshot(path=str(shots / f"connected-{prefix}{engine}-cart-single-unit.png"), full_page=True)
                purchased = page.evaluate(
                    "key=>window.CARTRAY_STOREFRONT.previewCatalogue.products.find(p=>p.product_key===key)", keys[0]
                )
                order_reference = 'cr_' + 'a' * 32
                receipt = {"currency": purchased["currency"], "order_reference": order_reference, "items": [
                    {"product_key": keys[0], "quantity": 2, "unit_amount_minor": 1750}]}
                page.route("**/checkout-status?*",
                           lambda route: route.fulfill(json={"state": "confirmed", "receipt": receipt}))
                page.goto(args.origin + "/purchase-return/?checkout=complete&session_id=cs_test_presentation")
                page.wait_for_selector('.cr-confirmation-item')
                label = page.locator('.cr-confirmation-item').inner_text()
                check(engine + " confirmation uses title without internal key",
                      purchased['title'] in label and keys[0] not in label and '× 2' in label)
                check(engine + " confirmation displays authoritative reference as text",
                      page.locator('.cr-confirmation-reference').inner_text() == 'Order reference: ' + order_reference)
                original_viewport = page.viewport_size
                for width in (1440, 390, 320):
                    page.set_viewport_size({'width': width, 'height': 844})
                    reference_node = page.locator('.cr-confirmation-reference')
                    check(engine + f" confirmation reference visible at {width}",
                          reference_node.count() == 1 and reference_node.is_visible()
                          and reference_node.inner_text() == 'Order reference: ' + order_reference)
                    check(engine + f" confirmation reference stays inside its card at {width}",
                          reference_node.evaluate("""e=>{
                            const card=e.closest('.cr-checkout-state'),box=card.getBoundingClientRect();
                            const css=getComputedStyle(card),range=document.createRange();range.selectNodeContents(e);
                            const left=box.left+parseFloat(css.borderLeftWidth)+parseFloat(css.paddingLeft);
                            const right=box.right-parseFloat(css.borderRightWidth)-parseFloat(css.paddingRight);
                            const rects=[...range.getClientRects()];
                            return rects.length>0&&rects.every(r=>r.left>=left-1&&r.right<=right+1)}"""))
                    check(engine + f" confirmation reference reflows at {width}",
                          page.evaluate("document.documentElement.scrollWidth<=innerWidth+1"))
                    reference_shot = shots / f"connected-{prefix}{engine}-reference-{width}.png"
                    page.screenshot(path=str(reference_shot), full_page=True)
                page.set_viewport_size(original_viewport)
                page.screenshot(path=str(shots / f"connected-{prefix}{engine}-confirmation-label.png"), full_page=True)
                page.unroute("**/checkout-status?*")
                page.unroute("**/storefront-config.js", policy_source)
                page.unroute("**/site-config.js", policy_theme)
                def mixed_invitation(route):
                    route.fulfill(json={"store_name": "The Shop", "draft_scope": "mixed-store-scope",
                        "subjects": [
                            {"subject_id": "shop", "public_name": "The Shop", "progress": "available"},
                            {"subject_id": "kit", "public_name": names[0], "progress": "available"},
                            {"subject_id": "planter", "public_name": names[1], "progress": "available"}]})

                page.route("**/reviews/v1/invitation", mixed_invitation)
                page.goto(args.origin + "/review/#invitation=" + token + "&featured=kit")
                page.wait_for_selector("[data-product-chooser]")
                check(engine + " mixed review chooser has a generic accessible name",
                      page.get_by_role("group", name="Choose what to review", exact=True).count() == 1)
                check(engine + " native review choices accessible label",
                      page.locator("#content").get_attribute("aria-label") == "Your review choices")
                check(engine + " mixed invitation keeps shop and both products",
                      page.locator("[data-product-chooser] button").count() == 3)
                page.locator("[data-product-chooser] button").filter(has_text="The Shop").click()
                shop_form = page.locator("#content > form:visible")
                check(engine + " featured product does not hide shop review", "The Shop" in shop_form.inner_text())
                page.screenshot(path=str(shots / f"connected-{prefix}{engine}-store-review-mobile.png"), full_page=True)
                shop_form.locator('input[name="rating-stars"][value="5"]').check()
                with page.expect_response(lambda response: response.url.endswith("/reviews/v1/contributions")):
                    shop_form.locator('button[type="submit"]').click()
                check(engine + " shop uses same native submission endpoint", attempts[-1][1]["subject_id"] == "shop")
                page.unroute("**/reviews/v1/invitation", mixed_invitation)
                if errors:
                    print(json.dumps({"script_errors": errors}), flush=True)
                check(engine + " no script errors", not errors)
                context.close()
                check_receipt_only_email_retry(browser, engine)
                check_assistance_repair(browser, engine)
                completed_engines.append(engine)
            except Exception as error:
                checks.append({"name": engine + " browser execution", "passed": False, "error": str(error)})
                raise
            finally:
                browser.close()
                results.write_text(
                    json.dumps(
                        {
                            "lane": "HTTP real adapter/native clients; API fixture responses only; no hosted claims",
                            "composition": args.label or "classic",
                            "completed_engines": completed_engines,
                            "complete": len(completed_engines) == len(args.engines.split(",")),
                            "checks": checks,
                        },
                        indent=2,
                    )
                    + "\n"
                )
            print(engine + " passed", flush=True)
    print(f"{len(checks)} connected checks passed: {args.engines}")


if __name__ == "__main__":
    main()
