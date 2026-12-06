"""Exercise manager intake and multi-option controls through the real local UI/API.

Requires scripts/demo.py and its sandbox DB below this repository's var/ folder.
The choice ticket is an explicitly seeded UI contract fixture with no executable
node/effects. It proves option serialization/persistence, not quote ingestion.
Run: uv run --all-packages --with playwright python scripts/verify_manager_requests.py --db var/<demo>/harness.db --out var/request-proof
"""
import argparse
import json
import shutil
import sqlite3
import uuid
from pathlib import Path
from urllib.parse import urlparse

from amber_harness import core
from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[1]
parser = argparse.ArgumentParser()
parser.add_argument('--db', type=Path, required=True)
parser.add_argument('--url', default='http://127.0.0.1:5273')
parser.add_argument('--out', type=Path, required=True)
args = parser.parse_args()
db = args.db.resolve()
assert db.is_relative_to(ROOT / 'var') and db.name == 'harness.db' and db.is_file(), 'Local disposable demo DB only'
assert urlparse(args.url).hostname in ('localhost', '127.0.0.1'), 'Loopback demo only'
args.out.mkdir(parents=True, exist_ok=True)

with sync_playwright() as playwright:
    browser = playwright.chromium.launch(executable_path=shutil.which('chromium'), args=['--no-sandbox'])
    page = browser.new_page(viewport={'width':1440,'height':1000})
    errors = []
    page.on('pageerror', lambda error: errors.append(str(error)))
    page.goto(args.url)
    assert page.evaluate("async()=>{const {demo}=await import('/src/api.ts');return demo.status()}") is not None
    page.get_by_role('button', name='New job', exact=True).click()
    page.get_by_label('Job goal').fill('Get the 480 V switchgear package for Project Alpha ordered by 2027-03-15 within budget X')
    page.get_by_role('button', name='Create job', exact=True).click()
    field = page.get_by_label('Project budget cap (USD)', exact=True)
    expect(field).to_be_visible(timeout=20000)

    # With the new intake request alongside the original award, the inbox
    # exposes its queue filter. Search by the label the manager actually sees.
    inbox = browser.new_page(viewport={'width':1440,'height':1000})
    inbox.on('pageerror', lambda error: errors.append(str(error)))
    inbox.goto(f'{args.url.rstrip("/")}/?view=actions')
    queue = inbox.get_by_role('complementary', name='Requests queue')
    search = queue.get_by_label('Find a request')
    expect(search).to_be_visible(timeout=20000)
    award = queue.get_by_role('button').filter(has_text='Approve draft')
    expect(award).to_be_visible()
    all_requests = queue.get_by_role('button').count()
    assert all_requests > 1
    search.fill('no-such-request')
    expect(queue.get_by_text('No matching requests', exact=True)).to_be_visible()
    search.fill('Approve draft')
    expect(queue.get_by_role('button')).to_have_count(1)
    expect(queue.get_by_role('button')).to_contain_text('Approve draft')
    search.clear()
    expect(queue.get_by_role('button')).to_have_count(all_requests)
    inbox.close()

    field.fill('1450000')
    ticket = page.locator('[data-ticket-id]').filter(has=field)
    ticket.get_by_role('button', name='Review information', exact=True).click()
    dialog = page.get_by_role('dialog', name='Confirm updated information')
    expect(dialog).to_contain_text('1450000')
    dialog.get_by_label('Note for the job record (optional)').fill('Budget confirmed for UI verification.')
    dialog.get_by_role('button', name='Confirm updated information', exact=True).click()
    expect(page.get_by_text('Decision recorded', exact=True)).to_be_visible(timeout=10000)
    state = page.evaluate("""async()=>{const {api}=await import('/src/api.ts');const id=new URLSearchParams(location.search).get('job');return {id,tickets:await api.hitl(id),ledger:await api.ledger(id)}}""")
    budget = next(t for t in state['tickets'] if t['node_id'] == 'intake:budget_cap_usd')
    assert budget['status'] == 'EDITED' and budget['resolution']['constraint_patch'] == {'budget_cap_usd':1450000}
    assert budget['resolution']['comment'] == 'Budget confirmed for UI verification.'
    assert len(state['ledger']) == 0
    page.screenshot(path=str(args.out/'information-recorded.png'), full_page=True)

    # Seed only an inert choice fixture on the SAME verified local job. A transaction
    # serializes this fixture with the sandbox engine; it cannot dispatch a tool.
    connection = sqlite3.connect(db, timeout=10)
    connection.row_factory = sqlite3.Row
    with connection:
        assert connection.execute('SELECT 1 FROM jobs WHERE job_id=?', (state['id'],)).fetchone(), 'Wrong DB for this server'
        node = 'ui-contract-choice:' + uuid.uuid4().hex
        options = [{'option_id':'hold','label':'Hold vendor','effect':'Keep the vendor out until clarified'},
                   {'option_id':'use_attachment','label':'Use the attachment','effect':'Use the attachment figures'},
                   {'option_id':'discard','label':'Discard quote','effect':'Drop this quote'}]
        fixture = core.new_ticket(state['id'], node, 0, trigger_type='EVIDENCE_CONFLICT', severity='HIGH',
            title='UI contract fixture: choose how to resolve conflicting figures',
            question='This inert sandbox fixture checks that a selected option is preserved. It has no executable action.',
            options=options, proposed_diff={'ui_contract_fixture':True})
        core.emit(connection, state['id'], 'HITL_OPENED', node_id=node,
            payload={'hitl_id':fixture['id'], 'trigger_type':'EVIDENCE_CONFLICT','severity':'HIGH','title':fixture['title']},
            proj=[{'t':'hitl','status':'OPEN',**fixture}])
    connection.close()
    page.goto(args.url.rstrip('/') + f'/?view=detail&job={state["id"]}&tab=hitl&request={fixture["id"]}')
    choice = page.get_by_role('radio', name='Use the attachment', exact=False)
    expect(choice).to_be_visible(timeout=10000)
    choice.check()
    page.get_by_role('button', name='Review selected option', exact=True).click()
    dialog = page.get_by_role('dialog', name='Confirm approval')
    expect(dialog).to_contain_text('Use the attachment figures')
    dialog.get_by_role('button', name='Confirm approval', exact=True).click()
    expect(page.get_by_text('Decision recorded', exact=True)).to_be_visible(timeout=10000)
    resolved = page.evaluate("""async id=>{const {api}=await import('/src/api.ts');return {tickets:await api.hitl(id),ledger:await api.ledger(id)}}""", state['id'])
    decision = next(t for t in resolved['tickets'] if t['hitl_id'] == fixture['id'])
    assert decision['status'] == 'APPROVED' and decision['resolution']['option_id'] == 'use_attachment'
    assert len(resolved['ledger']) == 0
    page.screenshot(path=str(args.out/'choice-recorded.png'), full_page=True)
    assert not errors, errors
    report = {'status':'PASS','data':'Local scripts/demo.py; real composer/intake; inert seeded multi-option contract fixture',
        'queue_search_matches_displayed_request_title':True,
        'intake_status':budget['status'], 'saved_budget':budget['resolution']['constraint_patch'],
        'note_persisted':True, 'choice_status':decision['status'], 'option_id':decision['resolution']['option_id'],
        'job_external_effects':0, 'page_errors':errors}
    (args.out/'request-verification.json').write_text(json.dumps(report,indent=2)+'\n')
    print(json.dumps(report,indent=2))
    browser.close()
