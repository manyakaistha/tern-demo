"""Record one actual local sandbox approval in a short, bounded browser session.
Run with uv run --no-project --with playwright python scripts/record_tactile_approval.py.
Response delivery is delayed 1800ms to expose pending state, not to benchmark latency.
"""
import json
from pathlib import Path
from playwright.sync_api import sync_playwright, expect

import argparse
parser=argparse.ArgumentParser()
parser.add_argument('--out',default='docs/design/independent-workspace/tactile-evidence')
args=parser.parse_args()
out = Path(args.out)
out.mkdir(parents=True,exist_ok=True)
with sync_playwright() as p:
    browser = p.chromium.launch(executable_path='/usr/bin/chromium', args=['--no-sandbox'])
    warm = browser.new_page()
    warm.goto('http://127.0.0.1:5273/?view=jobs')
    sandbox = warm.evaluate("async()=>{const {demo}=await import('/src/api.ts');return demo.status()}")
    assert sandbox is not None, 'Requires the local mock demo service'
    expect(warm.locator('.job-record').filter(has_text='Procure').first).to_be_visible(timeout=45000)
    warm.locator('.job-record').filter(has_text='Procure').first.click()
    warm.get_by_role('button', name='Review decision', exact=True).click()
    expect(warm.locator('.ticket.tk-OPEN .decision-offer')).to_contain_text('Draft order amount', timeout=15000)
    url = warm.url
    warm.close()
    page = browser.new_page(viewport={'width':1100,'height':900}, device_scale_factor=1,
                            record_video_dir=str(out/'motion-raw'), record_video_size={'width':880,'height':720})
    page.goto(url)
    approve = page.locator('.ticket.tk-OPEN .decision-actions .btn.primary').first
    expect(approve).to_be_enabled(timeout=15000)
    page.evaluate("""()=>{const f=window.fetch;window.fetch=async(...args)=>{const r=await f(...args);if(String(args[0]).includes('/resolve'))await new Promise(done=>setTimeout(done,1800));return r;}}""")
    approve.click()
    dialog = page.get_by_role('dialog', name='Confirm approval')
    expect(dialog).to_be_visible()
    page.wait_for_timeout(400)
    dialog.get_by_role('button', name='Confirm approval', exact=True).click()
    expect(page.get_by_text('Recording your decision', exact=True)).to_be_visible()
    page.locator('.action-request-state').scroll_into_view_if_needed()
    page.wait_for_timeout(300)
    page.screenshot(path=str(out/'motion-pending.png'))
    expect(page.get_by_text('Decision recorded', exact=True)).to_be_visible(timeout=15000)
    page.locator('.decision-outcome').scroll_into_view_if_needed()
    page.wait_for_timeout(750)
    page.screenshot(path=str(out/'motion-recorded.png'))
    state = page.evaluate("""async()=>{const {api}=await import('/src/api.ts');const j=(await api.jobs()).find(j=>j.job_type==='procure_package');return {tickets:await api.hitl(j.job_id),ledger:await api.ledger(j.job_id)}}""")
    assert any(t['status']=='APPROVED' and t['node_id']=='hitl_award' for t in state['tickets'])
    video = page.video
    page.wait_for_timeout(600)
    page.close()
    browser.close()
    (out/'short-motion-verification.json').write_text(json.dumps({'source':'Fresh scripts/demo.py local replay, initial V-C draft approval','response_delivery_delay_ms':1800,'pending_observed':True,'recorded_observed':True,'approved_ticket_persisted':True,'video':str(video.path())},indent=2)+'\n')
    print(video.path())
