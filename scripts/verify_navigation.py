"""Read-only user-path verification for top navigation and the floating activity panel.
Run against scripts/demo.py: uv run --no-project --with playwright python scripts/verify_navigation.py --out var/navigation-proof
"""
import argparse
import json
import shutil
from pathlib import Path
from urllib.parse import urlparse
from playwright.sync_api import expect, sync_playwright

parser = argparse.ArgumentParser()
parser.add_argument('--url', default='http://127.0.0.1:5273')
parser.add_argument('--out', type=Path, required=True)
args = parser.parse_args()
assert urlparse(args.url).hostname in ('localhost','127.0.0.1')
args.out.mkdir(parents=True, exist_ok=True)
with sync_playwright() as p:
    browser = p.chromium.launch(executable_path=shutil.which('chromium'), args=['--no-sandbox'])
    page = browser.new_page(viewport={'width':1440,'height':1000})
    errors = []
    page.on('pageerror',lambda error:errors.append(str(error)))
    page.goto(args.url + ("&" if "?" in args.url else "?") + "view=actions")
    expect(page.locator('.decision-offer')).to_contain_text('Cobalt',timeout=20000)
    state = page.evaluate("async()=>{const {api,ws,demo}=await import('/src/api.ts');return {jobs:await api.jobs(),requests:await ws.nextActions(),demo:await demo.status()}}")
    assert state['demo'] is not None and state['requests']['items']
    request = state['requests']['items'][0]
    finished = next(job for job in state['jobs'] if job['status']=='SUCCEEDED')
    stage = page.locator('.workspace-stage').bounding_box()
    assert stage['width']>=1400 and stage['x']<=20,stage
    before = page.locator('.manager-inbox').bounding_box()
    trigger = page.locator('.activity-trigger')
    panel = page.get_by_role('dialog',name='Recent activity',exact=True)
    assert trigger.bounding_box()['width']<190
    expect(panel).not_to_be_visible()
    page.screenshot(path=str(args.out/'top-menu-desktop.png'))
    trigger.hover()
    expect(panel).to_be_visible()
    requested_job = next(job for job in state['jobs'] if job['job_id'] == request['job_id'])
    expect(panel).to_contain_text(requested_job['goal_text'])
    expect(panel).to_contain_text(finished['goal_text'])
    after = page.locator('.manager-inbox').bounding_box()
    assert before['x']==after['x'] and before['width']==after['width']
    page.screenshot(path=str(args.out/'activity-open.png'))
    page.mouse.move(900,120)
    expect(panel).not_to_be_visible()
    trigger.click()
    page.mouse.move(900,120)
    expect(panel).to_be_visible()
    page.get_by_role('heading',name='Review inbox',exact=True).click()
    expect(panel).not_to_be_visible()
    page.mouse.move(900,120)
    trigger.focus()
    expect(panel).to_be_visible()
    page.keyboard.press('Tab')
    expect(page.get_by_role('button',name='Close recent activity',exact=True)).to_be_focused()
    page.keyboard.press('Escape')
    expect(panel).not_to_be_visible()
    expect(trigger).to_be_focused()
    page.keyboard.press('Tab')
    assert not page.locator('#recent-activity').evaluate('(el)=>el.contains(document.activeElement)')
    trigger.hover()
    panel.locator('.activity-items button').filter(has_text=finished['goal_text']).click()
    expect(page.get_by_role('heading',name=finished['goal_text'],exact=True)).to_be_visible()
    expect(panel).not_to_be_visible()
    expect(page.get_by_role('navigation',name='Workspace').get_by_role('button',name='Jobs',exact=True)).to_have_attribute('aria-current','page')
    trigger.hover()
    panel.locator('.activity-items button').filter(has_text=requested_job['goal_text']).click()
    expect(page.locator('.decision-offer')).to_contain_text('Cobalt',timeout=15000)
    assert request['ref'] in page.url
    page.locator('.topbar-search').click()
    dialog=page.get_by_role('dialog',name='Search jobs and navigate')
    expect(dialog).to_be_visible()
    dialog.get_by_label('Search commands').fill(finished['goal_text'])
    dialog.get_by_role('button',name=finished['goal_text'],exact=False).click()
    expect(page.get_by_role('heading',name=finished['goal_text'],exact=True)).to_be_visible()
    nav=page.get_by_role('navigation',name='Workspace')
    page.get_by_role('button',name='Settings',exact=True).click()
    expect(page.get_by_role('heading',name='Connections',exact=True)).to_be_visible()
    nav.get_by_role('button',name='Jobs',exact=True).click()
    expect(page.get_by_role('heading',name='Jobs',exact=True)).to_be_visible()
    layout_failures = []
    for width in [1024,820,390]:
        page.set_viewport_size({'width':width,'height':844})
        if not page.evaluate('document.documentElement.scrollWidth<=innerWidth'):
            layout_failures.append({'width':width,'issue':'Horizontal overflow'})
        for button in nav.get_by_role('button').all():
            box=button.bounding_box()
            if box['x'] < 0 or box['x'] + box['width'] > width or box['height'] < 44:
                layout_failures.append({'width':width,'button':button.inner_text(),
                                        'required_height_css_px':44,'bounds':box})
    page.screenshot(path=str(args.out/'top-menu-mobile.png'),full_page=True)
    page.set_viewport_size({'width':1440,'height':1000})
    page.emulate_media(reduced_motion='reduce')
    page.get_by_role('heading',name='Jobs',exact=True).focus()
    trigger.focus()
    expect(panel).to_be_visible()
    assert page.locator('.activity-popover').evaluate('(el)=>getComputedStyle(el).transitionDuration')=='0s'
    page.keyboard.press('Escape')
    touch=browser.new_context(viewport={'width':390,'height':844},is_mobile=True,has_touch=True)
    mobile=touch.new_page()
    mobile.goto(args.url)
    mobile.locator('.activity-trigger').tap()
    mp=mobile.get_by_role('dialog',name='Recent activity',exact=True)
    expect(mp).to_be_visible()
    expect(mp).to_contain_text(finished['goal_text'],timeout=15000)
    mobile.screenshot(path=str(args.out/'activity-mobile.png'))
    mobile.get_by_role('button',name='Close recent activity',exact=True).tap()
    expect(mp).not_to_be_visible()
    assert not errors,errors
    report={'status':'FAIL' if layout_failures else 'PASS','data':'scripts/demo.py, local mock providers; navigation is read-only','desktop':[1440,1000],'responsive_widths':[1024,820,390],'full_width_workspace':True,'hover_open_leave_close':True,'click_pin_outside_dismiss':True,'keyboard_tab_escape_focus':True,'request_and_finished_job_links':True,'top_search_and_navigation':True,'touch_open_close':True,'overlay_does_not_reflow_review':True,'reduced_motion':True,'page_errors':errors,'layout_failures':layout_failures}
    (args.out/'navigation-verification.json').write_text(json.dumps(report,indent=2)+'\n')
    print(json.dumps(report,indent=2))
    browser.close()
    assert not layout_failures, layout_failures
