"""Run with Playwright + Chromium; exercise real card DOM under HA state updates."""
import os
import threading
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]

class Quiet(SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass

server = ThreadingHTTPServer(('127.0.0.1', 0), partial(Quiet, directory=str(ROOT)))
threading.Thread(target=server.serve_forever, daemon=True).start()
try:
    with sync_playwright() as p:
        browser = p.chromium.launch(channel=os.environ.get("PLAYWRIGHT_CHANNEL"))
        page = browser.new_page(viewport={'width':1800,'height':1400})
        errors = []
        page.on('pageerror', lambda error: errors.append(str(error)))
        page.goto(f'http://127.0.0.1:{server.server_port}')
        source = (ROOT / 'thermostat-pro-timeline.js').read_text(encoding='utf-8')
        page.add_script_tag(content=source.replace('import.meta.url', '"http://localhost/card.js"'))
        page.evaluate('''async () => {
          const card = document.createElement('thermostat-timeline-card');
          card._loadStore = async () => {};
          card._hydrateUiNamesFromBackend = async () => {};
          card._debouncedSaveStore = () => {};
          card._startStoreWatchTimer = () => {};
          card.setConfig({entities:['climate.room'], auto_apply:false, storage_enabled:true});
          document.body.replaceChildren(card);
          card.hass = {states:{'climate.room':{state:'heat',attributes:{temperature:21,current_temperature:20}}},
            locale:{language:'en'}, language:'en', user:{is_admin:true}};
          await new Promise(resolve => setTimeout(resolve, 0));
          card._schedules['climate.room'] = {defaultTemp:18,blocks:[{id:'test',startMin:0,endMin:1440,temp:21}]};
          card._render();
          window.card = card;
          window.originalBlock = card.shadowRoot.querySelector('.block');
          if (!window.originalBlock) throw Error('No timeline block rendered');
          window.editCount = 0;
          card._openEditor = () => window.editCount++;
        }''')
        block = page.locator('thermostat-timeline-card .block').first
        block.click()
        page.evaluate('''() => {
          for (let i=0;i<20;i++) card.hass = {...card._hass, states:{...card._hass.states,'sensor.unrelated':{state:String(i)}}};
          if (originalBlock !== card.shadowRoot.querySelector('.block')) throw Error('Unrelated state update replaced block');
        }''')
        block.click(click_count=2)
        assert page.evaluate('window.editCount') == 1
        page.evaluate('''() => {
          const tap = () => originalBlock.dispatchEvent(new TouchEvent('touchend', {bubbles:true, cancelable:true}));
          tap();
          card.hass = {...card._hass, states:{...card._hass.states,'sensor.unrelated':{state:'next'}}};
          tap();
        }''')
        assert page.evaluate('window.editCount') == 2
        assert not errors, errors
        print('PASS: block DOM, double-click and double-tap survive unrelated HA updates')
        page.evaluate('''() => {
          Object.assign(card._config,{weekdays_enabled:true,weekdays_view:'one_room_all_days',weekdays_mode:'all_7'});
          const row=card._schedules['climate.room'];
          row.weekly={mode:'all_7',days:{mon:[{id:'m',temp:24,startMin:0,endMin:1440}],fri:[{id:'f',temp:18,startMin:0,endMin:1440}]}};
          delete row.weekly_modes;
          card._saveStore=async()=>window.payload=card._makeStoragePayload();
          card._render();
        }''')
        page.set_default_timeout(10000)
        page.locator('.toolbar').filter(has_text='Copy plan').first.locator('.tools-toggle').click()
        page.get_by_text('Copy plan',exact=True).first.click()
        page.locator('.toolbar').filter(has_text='Paste plan').nth(3).locator('.tools-toggle').click()
        page.get_by_text('Paste plan',exact=True).nth(3).click()
        assert page.evaluate('''() => {
          const w=payload.weekdays['climate.room'];
          return w.weekly.days.fri[0].temp===24 && w.weekly.days.fri[0].id===w.weekly_modes.all_7.days.fri[0].id;
        }''')
        print('PASS: Chrome Monday to Friday copy/paste including save payload')
        page.evaluate('''() => {
          const r=card._schedules['climate.room'];
          card._config.profiles_enabled=true;
          r.profiles={Away:{blocks:[]}};
          r.activeProfile=card._globalProfile='Away';
          card._apiSupported=()=>true;
          card._apiFetchVersion=async()=>{window.pollCount=(window.pollCount||0)+1;return {version:1};};
          card._lastVersion=card._lastSettingsVersion=card._lastColorsVersion=card._lastWeekdayVersion=card._lastProfileVersion=1;
          Object.getPrototypeOf(card)._startStoreWatchTimer.call(card);
        }''')
        page.wait_for_function('window.pollCount>=1',timeout=14000)
        assert page.evaluate("card._makeStoragePayload().settings.global_profile")=='Away'
        assert not errors,errors
        print('PASS: active profile after real polling interval')
        page.set_viewport_size({'width':375, 'height':812})
        page.evaluate('''() => {
          card._config.away = {enabled:true, persons:[], target_c:17};
          card._settingsPopupTab = 'away';
          card._openSettingsPopup();
        }''')
        page.locator('.sp-away-add').click()
        dates = page.locator('.away-period input')
        dates.first.fill('2027-01-10')
        dates.last.fill('2027-01-09')
        page.locator('.settings-save').click()
        assert page.locator('.sp-away-planned [role=alert]').is_visible()
        assert page.locator('.away-period').evaluate('el => el.scrollWidth <= el.clientWidth')
        dates.last.fill('')
        page.locator('.sp-away-add').click()
        dates.nth(2).fill('2027-01-15')
        dates.last.fill('2027-01-20')
        page.locator('.settings-save').click()
        page.wait_for_function('window.payload?.settings?.away?.periods?.length === 2')
        assert page.evaluate('payload.settings.away.periods') == [
            {'start':'2027-01-10', 'end':'2027-01-10'},
            {'start':'2027-01-15', 'end':'2027-01-20'}]
        assert not errors, errors
        print('PASS: mobile Away date validation, single day and range without tracking')
        browser.close()
finally:
    server.shutdown()
