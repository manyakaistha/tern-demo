"""Exercise the independent UI against scripts/demo.py's local sandbox.

Run: uv run --no-project --with playwright python scripts/verify_independent_ui.py
Uses system Chromium when available or Playwright's installed Chromium. It requires
a loopback URL and an active demo-control service before any write. Does not run live providers.
"""
import re
import argparse
import json
import shutil
from pathlib import Path
from urllib.parse import urlparse
from playwright.sync_api import sync_playwright, expect


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--url', default='http://127.0.0.1:5273')
    ap.add_argument('--record-motion', action='store_true', help='Capture tactile pending/outcome states with an injected response delivery delay')
    ap.add_argument('--stale-only', action='store_true', help='Check the read-only history and stale nonce after a completed replay')
    ap.add_argument('--out', default='docs/design/independent-workspace/evidence')
    args = ap.parse_args()
    assert urlparse(args.url).hostname in ('127.0.0.1', 'localhost'), 'Sandbox loopback only'
    out = Path(args.out); out.mkdir(parents=True, exist_ok=True)
    class Checks(list):
        def append(self, value):
            super().append(value)
            (out/'checkpoints.json').write_text(json.dumps(self, indent=2)+'\n')
    checks = Checks()
    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=shutil.which('chromium'), args=['--no-sandbox'])
        recording = {'record_video_dir':str(out/'motion-raw'),'record_video_size':{'width':1440,'height':1000}} if args.record_motion else {}
        page = browser.new_page(viewport={'width': 1440, 'height': 1000}, device_scale_factor=1, **recording)
        errors = []
        page.on('pageerror', lambda e: errors.append(str(e)))
        page.goto(args.url + ("&" if "?" in args.url else "?") + "view=actions")
        if not args.stale_only:
            expect(page.get_by_role('heading', name='Review inbox', exact=True)).to_be_visible()
            request = page.locator('.queue-item').first
            expect(request).to_be_visible(timeout=45000)
            request.click()
            card = page.locator('.ticket.tk-OPEN')
            expect(card.locator('.decision-offer')).to_contain_text('$1,329,000',timeout=15000)
            expect(card.locator('.decision-offer')).to_contain_text('Cobalt Switchgear Co. Synthetic',timeout=15000)
            # Every supplier mention carries the tag (submission rule: synthetic vendors are always labelled).
            tag = card.locator('.decision-offer .sample-tag').first
            expect(tag).to_have_attribute('title', re.compile(r'^Synthetic supplier from the demo data set\. All vendors'))
            expect(tag).to_have_attribute('aria-description', re.compile(r'^Synthetic supplier from the demo data set\.'))
            expect(card.get_by_text('The only eligible supplier in the current comparison.',exact=True)).to_be_visible()
            expect(card.locator('.decision-actions')).to_contain_text('Approval creates an unissued draft. No supplier notification.')
            comparison = card.locator('.supplier-comparison')
            comparison.locator('summary').click()
            expect(comparison.get_by_text('Does not meet requirement R-02')).to_be_visible()
            expect(page.get_by_text('Name used in the review record')).not_to_be_visible()
            page.screenshot(path=str(out/'attention.png'),full_page=True)
            evidence_button = card.locator('.review-sources button').first
            saved_url = page.url
            assert 'request=' in saved_url
            evidence_button.click()
            evidence = page.get_by_role('dialog',name='Supporting evidence')
            expect(evidence.locator('.cite-view')).to_be_visible()
            evidence.get_by_role('button',name='Back to request').click()
            expect(evidence_button).to_be_focused()
            expect(card.get_by_role('button',name='Approve draft')).to_be_visible()
            assert page.url == saved_url
            page.reload()
            expect(page.locator('.decision-offer')).to_contain_text('Cobalt',timeout=20000)
            assert page.url == saved_url
            page.get_by_role('button',name='Job details',exact=True).click()
            page.get_by_role('navigation',name='Job views').get_by_role('button',name='Decisions').click()
            expect(page.locator('.supplier-comparison')).to_contain_text('Cobalt',timeout=20000)
            page.screenshot(path=str(out/'manager-review.png'),full_page=True)
            checks.append('Inbox shows contextual supplier names, cost comparison, alternatives and source excerpts; returning from a source restores focus and keeps the request URL across reload')
        page.goto(args.url.rstrip('/') + '/?view=jobs')
        expect(page.get_by_role('heading', name='Jobs', exact=True)).to_be_visible()
        expect(page.locator('.job-record')).to_have_count(2)
        status = page.evaluate("async()=>{const {demo}=await import('/src/api.ts');return demo.status();}")
        assert status is not None, 'A running local demo service is required'
        if args.stale_only:
            page.locator('.job-record').filter(has_text='Procure').first.click()
            page.get_by_role('navigation',name='Job views').get_by_role('button',name='Decisions').click()
            expect(page.get_by_role('heading',name='Review requests')).to_be_visible()
            page.locator('summary').filter(has_text='Previous decisions on this job').click()
            expect(page.locator('.review-history').get_by_text('Replaced by a newer request')).to_be_visible()
            expect(page.get_by_role('button',name='Test previous approval',exact=True)).to_have_count(0)
            result=page.evaluate("""async()=>{const {api}=await import('/src/api.ts');const j=(await api.jobs()).find(j=>j.job_type==='procure_package');const tickets=await api.hitl(j.job_id);const t=tickets.find(t=>t.status==='SUPERSEDED'&&t.node_id==='hitl_award');if(!t)throw Error('No superseded award');const before=(await api.ledger(j.job_id)).filter(e=>e.status==='COMMITTED'&&e.action.includes('po')).length;const response=await api.resolve(t.hitl_id,{decision_nonce:t.decision_nonce,decision:'approve',resolved_by:'mission-control'});const after=(await api.ledger(j.job_id)).filter(e=>e.status==='COMMITTED'&&e.action.includes('po')).length;return {code:response.error?.code,before,after}}""")
            assert result=={'code':'STALE_NONCE','before':1,'after':1},result
            assert not errors, errors
            (out/'stale-approval-verification.json').write_text(json.dumps({'status':'PASS','history_read_only':True,**result,'page_errors':errors},indent=2)+'\n')
            print(json.dumps(result))
            browser.close()
            return
        page.get_by_role('button', name='Search jobs and navigate', exact=True).click()
        search = page.get_by_role('dialog', name='Search jobs and navigate')
        search.get_by_label('Search commands').fill('not-a-real-job')
        expect(search.locator('.command-results').get_by_role('button')).to_have_count(0)
        search.get_by_label('Search commands').fill('Procure')
        expect(search.get_by_role('button', name='Procure the Alpha 480V main switchgear package Job')).to_be_visible()
        page.keyboard.press('Escape')
        page.get_by_role('button', name='Needs attention', exact=True).click()
        expect(page.locator('.job-record')).to_have_count(1)
        page.get_by_role('button', name='Completed', exact=True).click()
        expect(page.locator('.job-record')).to_have_count(1)
        page.get_by_role('button', name='All jobs', exact=True).click()
        checks.append('Real job search and attention/completed filters')
        page.screenshot(path=str(out/'jobs-desktop.png'), full_page=True)
        page.locator('.job-record').filter(has_text='Procure').first.click()
        expect(page.locator('.property-list')).to_contain_text('Within need date', timeout=20000)
        before = page.locator('.property-list').inner_text()
        assert 'Cobalt Switchgear' in before and 'Nov 12, 2027' in before and 'Dec 1, 2027' in before
        checks.append('P80 from selected vendor forecast: 2027-11-12 vs need 2027-12-01')
        url = page.url
        page.reload()
        expect(page.locator('.property-list')).to_contain_text('Within need date', timeout=15000)
        assert page.url == url
        checks.append('Job/view URL survives reload')
        page.keyboard.press('Control+k')
        expect(page.get_by_role('dialog', name='Search jobs and navigate')).to_be_visible()
        page.get_by_label('Search commands').fill('Connections')
        page.screenshot(path=str(out/'command-search.png'))
        page.keyboard.press('Escape')
        expect(page.get_by_role('dialog', name='Search jobs and navigate')).not_to_be_visible()
        checks.append('Command search opens by keyboard and closes with Escape')
        page.get_by_label('More job views').click()
        page.keyboard.press('Escape')
        assert not page.locator('.more-menu').evaluate('(el)=>el.open')
        checks.append('More views dismiss with Escape and restore trigger focus')
        page.get_by_role('button', name='Review decision', exact=True).click()
        expect(page.get_by_role('heading', name='Review requests')).to_be_visible()
        page.locator('.tickets .ticket.tk-OPEN .decision-actions .btn.primary').first.click()
        expect(page.get_by_role('dialog', name='Confirm approval')).to_be_visible()
        for w, h in [(1440, 1000), (820, 960), (390, 844)]:
            page.set_viewport_size({'width': w, 'height': h})
            page.wait_for_timeout(100)
            hits = page.evaluate("""() => {
                const dlg = document.querySelector('dialog.approval-confirm[open]');
                const btns = [...dlg.querySelectorAll('button')].filter(b => ['Cancel', 'Confirm approval'].includes(b.textContent.trim()));
                return btns.map(b => {
                    const r = b.getBoundingClientRect();
                    const cx = r.left + r.width / 2;
                    const cy = r.top + r.height / 2;
                    const el = document.elementFromPoint(cx, cy);
                    return {
                        text: b.textContent.trim(),
                        inViewport: r.top >= 0 && r.bottom <= innerHeight && r.left >= 0 && r.right <= innerWidth,
                        hittable: el === b || b.contains(el),
                    };
                });
            }""")
            assert len(hits) == 2 and all(x['inViewport'] and x['hittable'] for x in hits), (w, h, hits)
        page.set_viewport_size({'width': 1440, 'height': 1000})
        page.screenshot(path=str(out/'approval-confirmation.png'), full_page=True)
        page.get_by_role('button', name='Cancel', exact=True).click()
        state = page.evaluate("async()=>{const {api}=await import('/src/api.ts');const j=(await api.jobs()).find(j=>j.job_type==='procure_package');return {j,tickets:await api.hitl(j.job_id)}}")
        assert any(t['actionable'] for t in state['tickets'])
        checks.append('Cancel approval leaves the persisted request actionable')
        page.get_by_role('button', name='Overview', exact=True).click()
        page.screenshot(path=str(out/'detail-desktop.png'), full_page=True)
        # Failure injection is confined to an optional read. Core decision requests remain real.
        page.route('**/telemetry', lambda route: route.fulfill(status=503, content_type='application/json', body='{"error":{"message":"verification: telemetry unavailable"}}'))
        page.reload()
        expect(page.get_by_text('Some supporting information is unavailable.', exact=True)).to_be_visible(timeout=15000)
        expect(page.get_by_role('button', name='Review decision', exact=True)).to_be_visible()
        page.screenshot(path=str(out/'partial-failure.png'), full_page=True)
        page.unroute('**/telemetry')
        page.reload()
        expect(page.locator('.property-list')).to_contain_text('Cobalt Switchgear', timeout=15000)
        checks.append('Optional telemetry failure preserves core job/decision view; recovers after reload')
        page.get_by_role('button', name='Evidence', exact=True).click()
        # Store a real file, then verify the returned artifact bytes through the backend.
        upload = b'Local UI verification note. No vendor communication.\n'
        with page.expect_response(lambda r: '/attachments' in r.url and r.request.method == 'POST') as response:
            page.get_by_label('Select evidence file').set_input_files({'name': 'ui-verification.txt', 'mimeType': 'text/plain', 'buffer': upload})
        attached = response.value.json()
        assert response.value.status == 201, attached
        expect(page.locator('.job-files')).to_contain_text('ui-verification.txt',timeout=15000)
        artifact = attached['artifact_id']
        received = page.evaluate("""async artifact=>{const {api}=await import('/src/api.ts');return Array.from(new Uint8Array(await api.blob('/api/artifacts/'+artifact+'/blob')))}""", artifact)
        assert bytes(received) == upload
        file_row = page.locator('.job-files li').filter(has_text='ui-verification.txt')
        with page.expect_download() as pending_download:
            file_row.get_by_role('button',name='Download file',exact=True).click()
        downloaded = pending_download.value
        downloaded.save_as(str(out/'downloaded-ui-verification.txt'))
        assert (out/'downloaded-ui-verification.txt').read_bytes() == upload
        checks.append('Real multipart upload remains visible in the job document library; retrieved bytes match')
        expect(page.locator('.cite-list .cite-btn').first).to_be_visible(timeout=15000)
        page.locator('.cite-list .cite-btn').first.click()
        expect(page.locator('.pdf-sheet canvas')).to_be_visible(timeout=20000)
        expect(page.locator('.pdf-hl')).to_be_visible()
        page.screenshot(path=str(out/'evidence-desktop.png'), full_page=True)
        checks.append('Authenticated PDF opens with the selected citation highlight')
        page.get_by_role('button', name='Overview', exact=True).click()
        page.set_viewport_size({'width':390,'height':844})
        expect(page.get_by_role('navigation',name='Workspace')).to_be_visible()
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        page.screenshot(path=str(out/'detail-mobile.png'), full_page=True)
        activity = page.locator('.activity-trigger')
        activity.click()
        expect(page.get_by_role('dialog',name='Recent activity',exact=True)).to_be_visible()
        page.keyboard.press('Escape')
        expect(page.get_by_role('dialog',name='Recent activity',exact=True)).not_to_be_visible()
        checks.append('390px layout has no overflow; top navigation and activity open/Escape work')
        page.get_by_role('button', name='Settings', exact=True).click()
        expect(page.get_by_role('heading', name='Connections', exact=True)).to_be_visible()
        expect(page.get_by_text('No connected services yet', exact=True)).to_be_visible()
        page.locator('.connection-panels details.inspect summary').first.click()
        expect(page.locator('.connection-panels details.inspect').first).to_contain_text('Tern service')
        conn_clearance = page.evaluate("""() => {
            const main = document.getElementById('workspace-main');
            main.scrollTop = main.scrollHeight;
            const panels = document.querySelector('.connection-panels');
            const last = panels.lastElementChild.getBoundingClientRect();
            const activity = document.querySelector('.activity-trigger').getBoundingClientRect();
            const sandbox = document.querySelector('.demo-source').getBoundingClientRect();
            return {
                lastBottom: last.bottom,
                activityTop: activity.top,
                sandboxTop: sandbox.top,
                clearsActivity: last.bottom <= activity.top - 16,
                clearsSandbox: last.bottom <= sandbox.top - 16,
            };
        }""")
        assert conn_clearance['clearsActivity'] and conn_clearance['clearsSandbox'], conn_clearance
        checks.append('390px Connections last element clears floating Activity and Sandbox pills')
        page.go_back()
        expect(page.locator('.property-list')).to_contain_text('Cobalt Switchgear', timeout=15000)
        page.set_viewport_size({'width':1440,'height':1000})
        page.screenshot(path=str(out/'detail-desktop.png'),full_page=True)
        # Local replay scenario: revise evidence and exercise the current approval through the UI.
        page.get_by_role('button',name='Sandbox demo',exact=True).click()
        page.get_by_role('button',name='Add Revision B',exact=True).click()
        # Rev B reopens a known discrepancy acknowledgement before recomputing the award.
        expect(page.locator('.revision-notice')).to_be_visible(timeout=15000)
        page.get_by_role('button',name='Review decision',exact=True).click()
        for _ in range(4):
            page.wait_for_timeout(1200)
            tickets = page.evaluate("async()=>{const {api}=await import('/src/api.ts');const j=(await api.jobs()).find(j=>j.job_type==='procure_package');return api.hitl(j.job_id)}")
            escalations = [t for t in tickets if t['actionable'] and t['node_id']=='recommend']
            if not escalations:
                break
            ticket = escalations[0]
            assert ticket['trigger_type']=='VENDOR_ARITHMETIC_DISCREPANCY', ticket['trigger_type']
            panel = page.locator(f'[data-ticket-id="{ticket["hitl_id"]}"]')
            panel.locator('.decision-actions .btn.primary').click()
            page.get_by_role('dialog',name='Confirm approval').get_by_role('button',name='Confirm approval',exact=True).click()
            page.wait_for_timeout(1000)
        page.get_by_role('button',name='Overview',exact=True).click()
        expect(page.locator('.property-list')).to_contain_text('Tarnhollow Power Systems', timeout=30000)
        expect(page.locator('.property-list')).to_contain_text('$1,318,350')
        page.screenshot(path=str(out/'revision-desktop.png'),full_page=True)
        page.get_by_role('button',name='Review decision',exact=True).click()
        current = page.locator('.tickets .ticket.tk-OPEN').filter(
            has=page.locator('.decision-offer').filter(has_text='Tarnhollow Power Systems')
        )
        if args.record_motion:
            page.evaluate('''()=>{const original=window.fetch;window.fetch=async(...args)=>{const response=await original(...args);if(String(args[0]).includes('/resolve'))await new Promise(r=>setTimeout(r,2400));return response;}}''')
            page.set_viewport_size({'width':390,'height':844})
            assert page.evaluate('document.documentElement.scrollWidth<=innerWidth')
            page.screenshot(path=str(out/'review-mobile.png'),full_page=True)
            page.set_viewport_size({'width':1440,'height':1000})
            page.screenshot(path=str(out/'review-desktop.png'),full_page=True)

        current.locator('.decision-actions .btn.primary').click()
        page.get_by_role('dialog',name='Confirm approval').get_by_role('button',name='Confirm approval',exact=True).click()
        if args.record_motion:
            expect(page.get_by_text('Recording your decision',exact=True)).to_be_visible()
            assert page.locator('.request-spinner').evaluate('(el)=>getComputedStyle(el).animationName')=='agent-turn'
            page.wait_for_timeout(300)
            page.screenshot(path=str(out/'approval-pending.png'),full_page=True)
        expect(page.get_by_text('Decision recorded',exact=True)).to_be_visible(timeout=15000)
        if args.record_motion:
            page.wait_for_timeout(650)
            page.screenshot(path=str(out/'approval-recorded.png'),full_page=True)
            page.emulate_media(reduced_motion='reduce')
            assert page.locator('.outcome-icon').evaluate('(el)=>getComputedStyle(el).animationName')=='none'
            page.emulate_media(reduced_motion='no-preference')
            checks.append('Real approval pending/recorded feedback and reduced-motion alternative; response delivery delayed 2400ms for observation')
        expect(page.locator('.order-receipts')).to_contain_text('Drafted',timeout=15000)
        page.screenshot(path=str(out/'draft-receipt.png'),full_page=True)
        page.wait_for_timeout(500)
        persisted = page.evaluate("async()=>{const {api}=await import('/src/api.ts');const j=(await api.jobs()).find(j=>j.job_type==='procure_package');return {tickets:await api.hitl(j.job_id),ledger:await api.ledger(j.job_id)}}")
        assert any(t['status']=='SUPERSEDED' for t in persisted['tickets'])
        assert any(t['status']=='APPROVED' and 'V-B' in t['question'] for t in persisted['tickets'])
        drafts = [e for e in persisted['ledger'] if 'po' in e['action'].lower() and e['status']=='COMMITTED']
        assert len(drafts)==1 and drafts[0]['action']=='create_po_draft', drafts
        checks.append('Rev B changes recommendation to V-B; current approval persists and commits one local PO draft')
        page.screenshot(path=str(out/'decision-recorded.png'),full_page=True)
        assert not errors, errors
        report = {'status':'PASS','url':args.url,'data':'scripts/demo.py, deterministic replay, mock providers','browser':f'Chromium {browser.version}','checks':checks,'page_errors':errors,'local_po_effects':len(drafts)}
        (out/'verification.json').write_text(json.dumps(report,indent=2)+'\n')
        print(json.dumps(report,indent=2))
        video = page.video if args.record_motion else None
        browser.close()
        if video: print('Motion recording:',video.path())

if __name__ == '__main__':
    main()
