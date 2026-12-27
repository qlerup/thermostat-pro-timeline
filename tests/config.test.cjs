const {test}=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const vm=require('node:vm');
const registry=new Map();
const context=vm.createContext({HTMLElement:class {},customElements:{get:n=>registry.get(n),define:(n,c)=>registry.set(n,c)},
  window:{},navigator:{language:'en'},console,localStorage:{getItem:()=>null,setItem(){}},setTimeout:()=>0,clearTimeout(){},setInterval:()=>0,clearInterval(){}});
vm.runInContext(fs.readFileSync(require('node:path').join(__dirname,'../thermostat-pro-timeline.js'),'utf8').replaceAll('import.meta.url',JSON.stringify('https://example.test/card.js')),context);
const Card=registry.get('thermostat-timeline-card');
function card(){
  const c=Object.create(Card.prototype);
  c._config={};c._schedules={};c._hasConfig=false;c._initialized=false;
  c.setConfig({entities:['climate.room']});
  c._hasConfig=true;
  return c;
}
test('repeated HA setConfig preserves settings edited in the card',()=>{
  const c=card();
  c._config.labels={'climate.room':'Living room'};
  c._config.temp_sensors={'climate.room':'sensor.temperature'};
  c._config.boiler_rooms=['climate.room'];
  c._config.boiler_enabled=true;c._config.boiler_min_temp=18;
  c.setConfig({entities:['climate.room']});
  assert.equal(c._config.labels['climate.room'],'Living room');
  assert.equal(c._config.temp_sensors['climate.room'],'sensor.temperature');
  assert.equal(c._config.boiler_enabled,true);
  assert.equal(c._config.boiler_min_temp,18);
});
test('explicit YAML settings still override saved settings including empty maps',()=>{
  const c=card();c._config.labels={'climate.room':'Living room'};
  c.setConfig({entities:['climate.room'],labels:{},boiler_enabled:false});
  assert.equal(Object.keys(c._config.labels).length,0);
  assert.equal(c._config.boiler_enabled,false);
});
test('sensor pause suppresses frontend scheduled writes and resumes when off',async()=>{
  const c=card();c._config.storage_enabled=false;c._config.auto_apply=true;
  c._config.pause_sensor_enabled=true;c._config.pause_sensor_entity='binary_sensor.summer';
  c._hass={states:{'binary_sensor.summer':{state:'on'}}};
  let writes=0;c._allTargetEntities=()=>['climate.room'];c._desiredFor=()=>20;
  c._getNowMin=()=>600;c._lastApplied={};c._applySetpointForEntity=async()=>writes++;
  await c._applyCurrentSetpoints(true);
  assert.equal(writes,0);assert.equal(c._isPaused(),true);
  c._hass.states['binary_sensor.summer'].state='off';
  assert.equal(c._isPaused(),false);
});

test('automatic hold controls save independently of manual pause settings', async () => {
  const c = card();
  const enabled = {};
  const duration = {};
  const controls = { '#manual-hold-enabled': enabled, '#manual-hold-duration': duration };
  c.shadowRoot = { querySelector: selector => controls[selector] };
  c._bindAutomationRule = () => {};
  c._initSettingsPopupDraft();
  c._renderSettingsPopupPauseTab();
  assert.equal(enabled.checked, true);
  assert.equal(duration.value, '0');

  duration.value = '60';
  duration.onchange();
  enabled.checked = false;
  enabled.onchange();
  assert.equal(duration.disabled, true);
  assert.equal(c._settingsPopupHasUnsaved(), true);
  c._applySettingsPopupDraftToConfig();
  assert.equal(c._config.show_pause_button, true);
  const rule = c._makeStoragePayload().settings.manual_target_hold;
  assert.equal(rule.enabled, false);
  assert.equal(rule.minutes, 60);

  const writes = [];
  c._config.storage_enabled = true;
  c._apiFetchState = async () => ({ settings: { manual_target_hold: { minutes: 30 } } });
  c._hass = { callService: async (domain, service, payload) => writes.push(payload.settings) };
  await c._saveStore(true, rule);
  await c._saveStore(true);
  assert.equal(writes[0].manual_target_hold.minutes, 60);
  assert.equal(Object.hasOwn(writes[1], 'manual_target_hold'), false);
});

for (const enabled of [false,true]) {
  for (const order of ['before','after']) {
    test(`frontend turn_on enabled=${enabled}, order=${order}`,async()=>{
      const c=card(),calls=[];
      c._config.turn_on={'climate.primary':{enabled,order}};
      c._groupPrimaryOf=()=> 'climate.primary';
      c._serviceTempFromC=x=>x;
      c._hass={states:{'climate.room':{state:'off',attributes:{hvac_modes:['off','heat']}}},
        callService:async(domain,service)=>calls.push(service)};
      await c._applySetpointForEntity('climate.room',20);
      assert.deepEqual(calls,enabled?(order==='before'?['set_hvac_mode','set_temperature']:['set_temperature','set_hvac_mode']):['set_temperature']);
    });
  }
}


test('HA updates preserve block DOM unless a configured entity or display setting changes',()=>{
  const c=card(); c._initialized=true;
  c._startStoreWatchTimer=()=>{}; c._setupBoilerControl=()=>{};
  let renders=0; c._render=()=>renders++;
  const room={state:'heat',attributes:{temperature:21}};
  const hass={states:{'climate.room':room,'sensor.unrelated':{state:'1'}},locale:{language:'en'}};
  c.hass=hass;
  assert.equal(renders,1);
  for(let i=0;i<20;i++) c.hass={...hass,states:{...hass.states,'sensor.unrelated':{state:String(i)}}};
  assert.equal(renders,1);
  c.hass={...hass,states:{...hass.states,'climate.room':{...room,state:'off'}}};
  assert.equal(renders,2);
  c.hass={...c._hass,locale:{language:'de'}};
  assert.equal(renders,3);
});

test('render watch includes nested mapping entities and sensors not present on first load',()=>{
  const c=card(); c._config.merges={'climate.room':['climate.child']};
  c._config.temp_sensors={'climate.room':'sensor.missing'};
  c._config.boiler_room_settings={'climate.room':{switch:'switch.boiler'}};
  c._hass={states:{}};
  assert.equal(c._hassRenderChanged(),true);
  assert.equal(c._hassRenderChanged(),false);
  for(const id of ['climate.child','sensor.missing','switch.boiler']) {
    c._hass={states:{...c._hass.states,[id]:{state:'on'}}};
    assert.equal(c._hassRenderChanged(),true,id);
    assert.equal(c._hassRenderChanged(),false,id);
  }
  delete c._hass.states['sensor.missing'];
  assert.equal(c._hassRenderChanged(),true);
  c._config.labels={'climate.room':'New label'};
  assert.equal(c._hassRenderChanged(),true);
});

test('editing defers relevant HA refresh without forgetting the pending change',()=>{
  const c=card(); c._initialized=true;
  c._startStoreWatchTimer=()=>{}; c._setupBoilerControl=()=>{};
  let renders=0; c._render=()=>renders++;
  c.hass={states:{'climate.room':{state:'heat'}}};
  c._editing=true;
  c.hass={states:{'climate.room':{state:'off'}}};
  assert.equal(renders,1);
  c._editing=false;
  c.hass=c._hass;
  assert.equal(renders,2);
});

test('shared storage card initialization does not send climate temperature commands',async()=>{
  const c=card(); c._config.storage_enabled=true;
  const calls=[];
  c._init=()=>{}; c._loadStore=async()=>{}; c._ensureSchedules=()=>{};
  c._hydrateUiNamesFromBackend=async()=>{}; c._hydrateInstanceCfgFromLocal=()=>{};
  c._restoreSyncDue=()=>{}; c._render=()=>{}; c._scheduleNextApply=()=>{};
  c._debouncedSaveStore=()=>{}; c._startStoreWatchTimer=()=>{}; c._setupBoilerControl=()=>{};
  c.hass={states:{'climate.room':{state:'heat',attributes:{temperature:22.5}}},
    callService:async(...args)=>calls.push(args)};
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(calls.filter(args=>args[0]==='climate').length,0);
});
const openSharedCard = async (api) => {
  const c = card();
  const actions = [];
  c._init = () => {};
  c._apiFetchState = async () => api;
  c._hydrateUiNamesFromBackend = async () => {};
  c._hydrateInstanceCfgFromLocal = () => {};
  c._restoreSyncDue = () => {};
  c._render = () => {};
  c._scheduleNextApply = () => {};
  c._startStoreWatchTimer = () => {};
  c._setupBoilerControl = () => {};
  c._startUiTimer = () => {};
  c._debouncedSaveStore = () => actions.push('save');
  c.hass = {
    states: {'climate.room': {state: 'heat', attributes: {temperature: 22.5}}},
    callService: async (domain, service) => actions.push(`${domain}.${service}`),
  };
  await new Promise(resolve => setImmediate(resolve));
  return {c, actions};
};

test('opening an existing shared card does not save over backend state', async () => {
  const {c, actions} = await openSharedCard({
    version: 2,
    schedules: {'climate.room': {defaultTemp: 21, blocks: []}},
    settings: {entities: ['climate.room'], auto_apply_enabled: true},
  });
  assert.equal(c._schedules['climate.room'].defaultTemp, 21);
  assert.deepEqual(actions, []);
  c.setConfig({entities: ['climate.room']});
  assert.deepEqual(actions, []);
  c.setConfig({entities: ['climate.room'], labels: {'climate.room': 'Kitchen'}});
  assert.deepEqual(actions, ['save']);
});

test('opening a card with empty shared storage still schedules initial setup', async () => {
  const {actions} = await openSharedCard({version: 0, schedules: {}, settings: {}});
  assert.deepEqual(actions, ['save']);
});

test('alarm states pause independently of binary and manual pause', () => {
  const c = card();
  const entity = 'alarm_control_panel.house';
  c._config.alarm_pause = { enabled: true, entity, states: ['armed_away', 'armed_vacation'] };
  c._hass = { states: { [entity]: { state: 'armed_home' } } };
  assert.equal(c._isPaused(), false);
  for (const state of ['armed_away', 'armed_vacation', 'unavailable']) {
    c._hass.states[entity].state = state;
    assert.equal(c._isPaused(), true);
  }
  c._pauseIndef = true;
  c._hass.states[entity].state = 'disarmed';
  assert.equal(c._isPaused(), true);
  c._pauseIndef = false;
  assert.equal(c._isPaused(), false);
});

test('automatic season reload preserves both schedules and the last known plan', () => {
  const c = card();
  const entity = 'sensor.season';
  const eid = 'climate.room';
  const winter = [{ startMin: 0, endMin: 1440, temp: 21 }];
  const summer = [{ startMin: 0, endMin: 1440, temp: 17 }];
  Object.assign(c._config, { seasonal_enabled: true, seasonal_mode: 'winter',
    season_follow: { enabled: true, entity, spring: 'summer', autumn: 'winter' } });
  c._hass = { states: { [entity]: { state: 'spring' } } };
  const row = c._schedules[eid] = { blocks: winter, seasons: { winter: {blocks: winter}, summer: {blocks: summer} } };
  c._syncSeasonalRowsToBucket();
  c._applySeasonalModeToRows();
  assert.equal(row.blocks[0].temp, 17);
  c._hass.states[entity].state = 'unavailable';
  assert.equal(c._seasonKey(), 'summer');
  c._hass.states[entity].state = 'autumn';
  c._applySeasonalModeToRows();
  assert.equal(row.blocks[0].temp, 21);
  assert.equal(row.seasons.summer.blocks[0].temp, 17);
});

test('workday combinations select saved timetables and fall back to the calendar day', () => {
  const c = card();
  c._todayKey = () => 'wed';
  const today = 'binary_sensor.today', tomorrow = 'binary_sensor.tomorrow';
  c._config.weekdays_enabled = true;
  c._config.workday_plans = { enabled: true, today, tomorrow, on_off: 'thu' };
  c._hass = { states: { [today]: {}, [tomorrow]: {} } };
  const row = { weekly: { days: { thu: [22], wed: [20] } }, blocks: [18] };
  for (const [a, b, day] of [['on','on','mon'], ['on','off','thu'], ['off','off','sat'], ['off','on','sun']]) {
    c._hass.states[today].state = a;
    c._hass.states[tomorrow].state = b;
    assert.equal(c._planDay(), day);
    assert.equal(c._activeWeekdayBlocks(row)[0], day === 'thu' ? 22 : 20);
  }
  c._hass.states[tomorrow].state = 'unavailable';
  assert.equal(c._planDay(), 'wed');
  c._config.workday_plans.enabled = false;
  c._hass.states[tomorrow].state = 'on';
  assert.equal(c._planDay(), 'wed');
});

test('trip start and end use Home Assistant time, including DST changes', () => {
  const c = card();
  c._hass = {config:{time_zone:'Europe/Copenhagen'}};
  Object.assign(c._config, {holidays_enabled:true, holidays_source:'manual', holiday_trips:[
    { start:'2026-10-25T02:15', end:'2026-10-25T03:30' },
    { start:'2026-03-29T02:15', end:'2026-03-29T04:00' }
  ]});
  const [autumn, spring] = c._tripIntervals();
  assert.equal(new Date(autumn[0]).toISOString(), '2026-10-25T00:15:00.000Z');
  assert.equal(new Date(autumn[1]).toISOString(), '2026-10-25T02:30:00.000Z');
  assert.equal(new Date(spring[0]).toISOString(), '2026-03-29T01:15:00.000Z');
  c._config.holidays_source = 'calendar';
  assert.equal(c._tripIntervals().length, 0);
});

for (const plan of ['holiday', 'profile']) {
  for (const [unit, input] of [['F', 63], ['C', 19]]) {
    test(`${plan} editor preserves ${input} ${unit} on create, edit and midnight split`, async () => {
      const c = card();
      const entity = 'climate.room';
      c._config.temp_unit = unit;
      c._schedules[entity] = { defaultTemp: 20, blocks: [] };
      const draft = { name: 'Home', rooms: { [entity]: [] } };
      if (plan === 'holiday') c._holidayDraft = draft;
      else c._profilesDraft = draft;
      const fields = {
        '.ed-temp': { value: String(input) }, '.ed-from': { value: '08:00' },
        '.ed-to': { value: '09:30' }, '.ed-mode': { value: '' }
      };
      c.shadowRoot = { querySelector: selector => fields[selector] };
      c._desiredNowSnapshot = () => ({});
      c._render = c._closeEditor = c._renderHolidayModal = c._renderProfilesModal = () => {};
      c._editing = { entity, ...(plan === 'holiday' ? { holiday: true } : { profileName: 'Home' }) };
      await c._saveEditor();
      const blocks = draft.rooms[entity];
      const expectedC = value => unit === 'F' ? (value - 32) * 5 / 9 : value;
      assert.equal(blocks.length, 1);
      assert.equal(blocks[0].temp, expectedC(input));
      c._editing.blockId = blocks[0].id;
      fields['.ed-temp'].value = String(input + 1);
      await c._saveEditor();
      assert.equal(blocks[0].temp, expectedC(input + 1));
      fields['.ed-from'].value = '22:00';
      fields['.ed-to'].value = '07:00';
      await c._saveEditor();
      assert.deepEqual(Array.from(blocks, b => [b.startMin, b.endMin, b.temp]), [
        [0, 420, expectedC(input + 1)], [1320, 1440, expectedC(input + 1)]
      ]);
    });
  }
}

test('_apiSupported and _apiGet do not read raw auth access_token', async () => {
  const c = card();
  c._hass = { auth: { data: { access_token: 'secret-token' } } };
  assert.equal(c._apiSupported(), false);
  assert.equal(await c._apiGet('thermostat_timeline/version'), null);
});

test('_apiGet prefers hass.callApi with normalized API path', async () => {
  const c = card();
  const calls = [];
  c._hass = {
    callApi: async (method, path) => { calls.push([method, path]); return { version: 3 }; },
    fetchWithAuth: async () => { throw new Error('should not fall back'); },
  };
  assert.equal(c._apiSupported(), true);
  assert.deepEqual(await c._apiGet('/api/thermostat_timeline/version'), { version: 3 });
  assert.deepEqual(calls, [['GET', 'thermostat_timeline/version']]);
  assert.equal(await c._apiGet('///'), null);
});

test('_apiGet falls back to hass.fetchWithAuth on same-origin /api/ path', async () => {
  const c = card();
  const calls = [];
  c._hass = {
    callApi: async () => { throw new Error('callApi unavailable'); },
    fetchWithAuth: async (url, opts) => {
      calls.push([url, opts.method, opts.credentials]);
      return { ok: true, json: async () => ({ ok: true }) };
    },
  };
  assert.equal(c._apiSupported(), true);
  assert.deepEqual(await c._apiGet('thermostat_timeline/state'), { ok: true });
  assert.deepEqual(calls, [['/api/thermostat_timeline/state', 'GET', 'same-origin']]);
});

test('_apiGet rejects external and protocol-relative URLs without making requests', async () => {
  const c = card();
  const calls = [];
  c._hass = {
    callApi: async (...args) => calls.push(['callApi', ...args]),
    fetchWithAuth: async (...args) => calls.push(['fetchWithAuth', ...args]),
  };
  assert.equal(await c._apiGet('//evil.example/steal'), null);
  assert.equal(await c._apiGet('https://evil.example/steal'), null);
  assert.deepEqual(calls, []);
});

test('_apiGet returns null when fetchWithAuth returns a non-OK response', async () => {
  const c = card();
  c._hass = {
    fetchWithAuth: async () => ({ ok: false, status: 500, json: async () => ({}) }),
  };
  assert.equal(c._apiSupported(), true);
  assert.equal(await c._apiGet('thermostat_timeline/state'), null);
});

test('standalone card wins registration only with a visible version warning',()=>{
  const warnings=[];
  const oldCard=class { static get version(){return '2026.01.18-boiler-domain';} };
  const existing=new Map([['thermostat-timeline-card',oldCard]]);
  const source=fs.readFileSync(require('node:path').join(__dirname,'../thermostat-pro-timeline.js'),'utf8');
  const load=()=>vm.runInNewContext(source.replaceAll('import.meta.url',"'demo'"),{
    HTMLElement:class {},window:{},navigator:{language:'en'},console:{...console,warn:m=>warnings.push(m)},
    customElements:{get:n=>existing.get(n),define:(n,c)=>existing.set(n,c)}
  });
  load();
  assert.equal(existing.get('thermostat-timeline-card'),oldCard);
  assert.equal(warnings.length,1);
  assert.ok(warnings[0].includes(oldCard.version) && warnings[0].includes(Card.version));
  existing.set('thermostat-timeline-card',Card);
  load();
  assert.equal(warnings.length,1);
});

test('paste updates both saved plans and keeps the same block IDs for editing',()=>{
  for (const [mode,group,targets] of [
    ['all_7','fri',['fri']],
    ['weekday_weekend','weekdays',['mon','tue','wed','thu','fri']],
    ['weekday_weekend','weekend',['sat','sun']],
    ['weekday_sat_sun','weekdays',['mon','tue','wed','thu','fri']],
    ['weekday_sat_sun','sat',['sat']],
    ['weekday_sat_sun','sun',['sun']]
  ]) {
    const c=card();
    c._config.weekdays_enabled=true;
    const row=c._schedules['climate.room']={weekly:{mode,days:{}}};
    const source=[{id:'original',startMin:0,endMin:1440,temp:24}];
    c._pasteDayPlan(row,mode,group,source);
    const saved=c._makeStoragePayload().weekdays['climate.room'];
    for (const day of c._weekdayNames()) {
      const blocks=saved.weekly.days[day];
      assert.deepEqual(blocks,saved.weekly_modes[mode].days[day]);
      assert.equal(blocks.length,targets.includes(day)?1:0);
      if (blocks.length) {
        assert.equal(blocks[0].temp,24);
        assert.notEqual(blocks[0].id,'original');
        assert.equal(c._getBlocksForDay(row,day)[0].id,blocks[0].id);
      }
    }
    assert.equal(source[0].id,'original');
  }
});

test('version polling preserves profiles until a real store refresh',async()=>{
  const c=card();
  c._config.profiles_enabled=true;
  c._config.storage_enabled=true;
  c._globalProfile='Away';
  const room=c._schedules['climate.room']={profiles:{Away:{}},activeProfile:'Away'};
  c._apiSupported=()=>true;
  let version=1, loads=0, tick;
  c._apiFetchVersion=async()=>({version});
  c._lastVersion=c._lastSettingsVersion=c._lastColorsVersion=c._lastWeekdayVersion=c._lastProfileVersion=1;
  c._loadStore=async()=>{loads++; c._globalProfile=room.activeProfile=null;};
  c._render=c._ensureSchedules=c._scheduleNextApply=()=>{};
  const original=context.setInterval;
  context.setInterval=fn=>{tick=fn;return 1;};
  try { c._startStoreWatchTimer(); } finally { context.setInterval=original; }
  for(let i=0;i<2;i++){
    tick();
    await new Promise(resolve=>setImmediate(resolve));
    assert.equal(room.activeProfile,'Away');
    assert.equal(c._makeStoragePayload().settings.global_profile,'Away');
  }
  assert.equal(loads,0);
  version++;
  tick();
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(loads,1);
  assert.equal(c._globalProfile,null);
});

test('Away dates cover local calendar days through both DST changes', () => {
  const c = card();
  c._hass = {config:{time_zone:'Europe/Copenhagen'}};
  c._config.away = {enabled:true, periods:[
    {start:'2026-03-29'}, {start:'2026-10-25'}, {start:'2026-12-27',end:'2026-12-30'},
    {start:'2026-02-29'}, {start:'2026-11-02',end:'2026-11-01'}, null
  ]};
  const intervals = c._awayIntervals();
  assert.equal(intervals.length, 3);
  assert.equal(intervals[0][1] - intervals[0][0], 23*3600000);
  assert.equal(intervals[1][1] - intervals[1][0], 25*3600000);
  const start = Date.parse('2026-12-26T23:00:00Z');
  const end = Date.parse('2026-12-30T23:00:00Z');
  assert.equal(c._plannedAwayEnd(start-1), 0);
  assert.equal(c._plannedAwayEnd(start), end);
  assert.equal(c._plannedAwayEnd(end-1), end);
  assert.equal(c._plannedAwayEnd(end), 0);
  c._config.away.enabled = false;
  assert.equal(c._plannedAwayEnd(start), 0);
});

test('planned absence caps shared rooms, preserves linked people and survives saving', () => {
  const c = card();
  const room = 'climate.room';
  const person = 'person.anna';
  c._hass = {states:{[person]:{state:'home'}},config:{time_zone:'UTC'}};
  c._schedules[room] = {blocks:[{startMin:0,endMin:1440,temp:21}]};
  const today = new Date().toISOString().slice(0,10);
  c._config.away = {enabled:true,periods:[{start:today}],target_c:17,persons:[],delay_enabled:true,delay_value:60};
  assert.equal(c._desiredTempFor(room,600),17);
  c._config.room_persons = {[room]:person};
  assert.equal(c._desiredTempFor(room,600),21);
  c._config.room_persons = {};
  c._config.away.persons = [person];
  assert.equal(c._desiredTempFor(room,600),17);
  c._config.away.bypass_end_ms = c._plannedAwayEnd();
  assert.equal(c._desiredTempFor(room,600),21);
  c.setConfig({entities:[room]});
  assert.equal(c._makeStoragePayload().settings.away.periods[0].start,today);
});
