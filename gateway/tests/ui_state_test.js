// Execute the actual console script against a minimal DOM/audio environment.
const fs = require('node:fs');
const vm = require('node:vm');
const assert = require('node:assert/strict');
const html = fs.readFileSync(process.argv[2], 'utf8');
const elements = new Map();
function element() {
  return {value:'auto_smart', disabled:false, textContent:'', children:[], style:{}, attributes:{},
    setAttribute(key,value) {this.attributes[key]=String(value);},
    getAttribute(key) {return this.attributes[key] ?? null;},
    appendChild(child) { this.children.push(child); },
    replaceChildren() {this.children=[];}, addEventListener() {},
    get childElementCount() {return this.children.length;},
    get firstChild() {return {remove:()=>this.children.shift()};}};
}
const sources = [];
const context = vm.createContext({
  console, ArrayBuffer, Uint8Array, Int16Array, Float32Array, DataView,
  document:{getElementById(id) {if (!elements.has(id)) elements.set(id,element());return elements.get(id);},
    createElement:element,addEventListener() {}},
  location:{protocol:'http:',host:'localhost'}, window:{}, navigator:{},
  setTimeout() {}, fetch:()=>Promise.resolve({json:()=>Promise.resolve({})}),
  WebSocket:class {static OPEN=1; constructor() {this.readyState=1;} send() {}},
});
vm.runInContext(html.split('<script>')[1].split('</script>')[0], context);
function run(s) {return vm.runInContext(s, context);}
run('updateSessionBadge(true); updateCallState("live")');
assert.equal(elements.get('btn-start').disabled,true);
run('updateCallState("armed"); ws.onmessage({data:JSON.stringify({type:"provider_sleep",sleeping:true})})');
assert.match(elements.get('b-gate').textContent,/待机休眠中/);
for (const data of ['{','null','[]','1']) context.WebSocket && run(`ws.onmessage({data:${JSON.stringify(data)}})`);
context.testAudio = {currentTime:0,destination:{},
  createBuffer:(_,len)=>({duration:len/16000,copyToChannel(){}}),
  createBufferSource() {const src={connect(){},disconnect(){},start(){},stop(){this.stopped=true;}};sources.push(src);return src;}};
run('audioCtx=testAudio; playPcm16(new ArrayBuffer(4), false); playPcm16(new ArrayBuffer(4), true)');
run('ws.onmessage({data:JSON.stringify({type:"flush"})})');
assert.equal(sources[0].stopped,true);
assert.equal(sources[1].stopped,undefined);
run('playPcm16(new ArrayBuffer(1), false); playPcm16(new ArrayBuffer(0), false)');
assert.equal(sources.length,2);
run('ws.onclose(); ws.readyState=3; sendCallAnswered(); stopSession(); sendInterrupt(); sendDtmf("1")');
assert.equal(sources[1].stopped,true);
assert.equal(elements.get('btn-answer-go').disabled,true);
assert.equal(elements.get('btn-stop').disabled,true);
assert.equal(elements.get('btn-start').disabled,true);
run('ws.onmessage({data:JSON.stringify({type:"init",endpoints:[],session_active:true,call_state:"armed",provider_sleeping:true})})');
assert.match(elements.get('b-gate').textContent,/待机休眠中/);
run('ws.onmessage({data:JSON.stringify({type:"call_state",state:"live",trigger:"auto_speech"})})');
assert.equal(elements.get('btn-arm-call').disabled,false);
run('ws.onmessage({data:JSON.stringify({type:"call_state",state:"armed"})})');
assert.equal(elements.get('btn-answer-go').disabled,false);
run('ws.onmessage({data:JSON.stringify({type:"session",active:false})})');
assert.equal(elements.get('btn-answer-go').disabled,true);
run('addLog("ai", "<img src=x onerror=alert(1)>")');
assert.equal(elements.get('log').children.at(-1).textContent,'<img src=x onerror=alert(1)>');
run('for(let i=0;i<1100;i++) addLog("sys","bounded")');
assert.equal(elements.get('log').children.length,1000);
console.log('Console reconnect, sleep, rearm, audio flush, malformed input, and XSS checks passed.');

run('for(let i=0;i<200;i++) playPcm16(new ArrayBuffer(640),false)');
assert.ok(run('playingSources.size') <= 51);
run('stopPlayback(); audioCtx.state="suspended"; playPcm16(new ArrayBuffer(640),false)');
assert.equal(run('playingSources.size'),0);

(async () => {
  let requested = 0, stopped = 0, release;
  context.navigator.mediaDevices = {getUserMedia() {
    requested++;
    return new Promise(resolve => {release=resolve;});
  }};
  context.testAudio.state = 'running';
  context.testAudio.createMediaStreamSource = () => ({connect(){},disconnect(){}});
  context.testAudio.createScriptProcessor = () => ({connect(){},disconnect(){}});
  const starting = run('toggleBrowserMic()');
  await run('toggleBrowserMic()');
  assert.equal(requested,1);
  release({getTracks:()=>[{stop(){stopped++;}}]});
  await starting;
  await run('toggleBrowserMic()');
  assert.equal(stopped,1);
  assert.equal(run('micSource'),null);
})().catch(error => {console.error(error); process.exitCode=1;});

// Engine discovery is the source of truth, including reserved plugin slots.
const catalog = [
  {id:'plugin_ready', name:'Custom voice', kind:'tts_pipeline', status:'ready', available:true,
   configured:true, default_model:'plugin-model', default_voice:'custom-speaker',
   models:['plugin-model'], voices:['custom-speaker'], option_schema:{type:'object'},
   capabilities:{duplex_audio:true,supports_barge_in:true,supports_speak_text:true,
                 requires_api_key:false,supported_nudge_scopes:['session','next_turn']}},
  {id:'web_chatgpt', name:'Web ChatGPT Voice Bridge', kind:'web_bridge', status:'planned',
   available:false,configured:true,models:[],voices:[],
   option_schema:{properties:{bridge_channel:{type:'string'}}},
   capabilities:{duplex_audio:true,supports_barge_in:true,requires_api_key:false,
                 supported_nudge_scopes:['session']}},
];
for (const id of ['tts_pipeline','web_gemini']) catalog.push({...catalog[1],id,
  kind:id === 'tts_pipeline' ? 'tts_pipeline' : 'web_bridge'});
context.catalog = catalog;
run('ws.readyState=WebSocket.OPEN; sessionActive=false; renderCatalog(catalog)');
assert.equal(elements.get('provider').value,'plugin_ready');
assert.equal(elements.get('model').value,'plugin-model');
assert.equal(elements.get('btn-start').disabled,false);
for (const id of ['tts_pipeline','web_gemini','web_chatgpt']) {
  run(`document.getElementById("provider").value=${JSON.stringify(id)}; populateProviderOptions(${JSON.stringify(id)}, "stale-model", "stale-voice")`);
  assert.equal(elements.get('btn-start').disabled,true);
  assert.equal(elements.get('model').disabled,true);
  assert.equal(elements.get('model').value,'');
  assert.equal(elements.get('model').placeholder,'预留接口 · 插件注册后启用');
  assert.equal(elements.get('voice').disabled,true);
  assert.equal(elements.get('voice').children.length,1);
  assert.equal(elements.get('voice').children[0].textContent,'预留接口 · 待接入');
  assert.equal(elements.get('voice').children[0].disabled,true);
}
assert.match(elements.get('engine-info').textContent,/预留接口/);
assert.match(elements.get('engine-schema').textContent,/bridge_channel/);
run('updateSessionBadge(false)');
assert.equal(elements.get('btn-start').disabled,true);
run('restoreSessionMetadata({provider:"plugin_ready",model:"running-model",voice:"special-voice"}); updateSessionBadge(true)');
assert.equal(elements.get('provider').value,'plugin_ready');
assert.equal(elements.get('model').value,'running-model');
assert.equal(elements.get('model').placeholder,'');
assert.equal(elements.get('model').disabled,false);
assert.equal(elements.get('voice').disabled,false);
assert.equal(elements.get('voice').children.at(-1).value,'special-voice');
assert.equal(elements.get('btn-start').disabled,true);
run('updateTelemetry({uplink_rms:8192,downlink_rms:16384,uplink_fps:50,downlink_fps:49,pacer_queue_ms:90,tx_fail:2,flushes:3})');
assert.equal(elements.get('vu-up-value').textContent,'8192 RMS');
assert.equal(elements.get('kpi-queue').textContent,'Queue 90 ms');
assert.ok(parseFloat(elements.get('vu-up-fill').style.width)>0);
run('setVu("up",Infinity); setVu("down",-1)');
assert.equal(elements.get('vu-up-fill').style.width,'0%');
assert.equal(elements.get('vu-down-fill').style.width,'0%');
context.sent = [];
run('ws.send=data=>sent.push(JSON.parse(data)); document.getElementById("nudge").value="later please"; document.getElementById("nudge-timing").value="next_turn"; document.getElementById("nudge-scope").value="session"; sendNudge()');
assert.equal(context.sent.at(-1).timing,'next_turn');
assert.equal(context.sent.at(-1).scope,'session');
run('updateDeviceBadge({connected:true,capture_mode:"process",id:"native",target:{name:"WeChat"},playback_device:"AudioUse Virtual Sink"})');
assert.match(elements.get('b-dev').textContent,/Desktop Native.*WeChat/);
assert.match(elements.get('b-usb').textContent,/AudioUse Virtual Sink/);
context.storage = {};
context.localStorage = {setItem:(key,value)=>{context.storage[key]=value;},getItem:key=>context.storage[key]};
run('document.getElementById("prompt").value="my saved prompt"; saveCustomPreset(); document.getElementById("prompt").value=""; loadCustomPreset()');
assert.equal(elements.get('prompt').value,'my saved prompt');
run('clearTranscript()');
assert.equal(elements.get('log').children.length,0);
console.log('Dynamic engine, planned slot, restored metadata, meters, nudge timing, desktop badge, and custom prompt checks passed.');

(async () => {
  // Let the initial defaults request settle before supplying doctor responses.
  await new Promise(setImmediate);
  assert.equal(elements.get('desktop-notice').textContent,
    '仅限本机：请在网关电脑上用 localhost / 127.0.0.1 打开控制台。');
  let requests=0;
  context.fetch=async () => {requests++; throw new Error('LAN must not inspect local devices');};
  await run('loadDesktopHealth(); refreshDesktopTargets(); startDesktop(); stopDesktop()');
  assert.equal(requests,0);
  assert.equal(elements.get('desktop-controls').disabled,true);

  context.doctor={os:{platform:'Darwin'},audiouse_pair_ready:true,fallback_drivers:[],
    playback_devices:[],recommended_playback_device:null,
    install_hint:'在仓库根目录执行：\ncd drivers/macos-virtual-mic && ./build.sh && sudo ./install.sh',
    desktop:{routing_hint:'Verbose English routing paragraph must not be appended.'}};
  context.fetch=async () => ({ok:true,json:async () => context.doctor});
  run('desktopAllowed=true');
  await run('loadDesktopHealth()');
  assert.equal(elements.get('desktop-notice').textContent,
    'Mac / 微信设置：在微信或通话 App 中把麦克风选为「AudioUse Virtual Mic」，下方选进程点启动即可。');
  assert.equal(elements.get('desktop-install-details').open,false);
  assert.equal(elements.get('install-hint').textContent,context.doctor.install_hint);
  assert.equal(elements.get('b-driver').textContent,'虚拟驱动: AudioUse Mic/Sink 就绪');

  context.doctor.audiouse_pair_ready=false;
  await run('loadDesktopHealth()');
  assert.equal(elements.get('desktop-notice').textContent,
    'Mac 尚未检测到虚拟驱动，请先安装驱动后再选进程（点开下方查看 1 行安装命令）。');
  assert.equal(elements.get('desktop-install-details').open,true);
  context.doctor.fallback_drivers=['blackhole'];
  await run('loadDesktopHealth()');
  assert.match(elements.get('desktop-notice').textContent,/选择对应虚拟麦克风/);
  assert.equal(elements.get('desktop-install-details').open,false);

  context.doctor.os.platform='Windows';
  context.doctor.fallback_drivers=['vb_cable'];
  await run('loadDesktopHealth()');
  assert.equal(elements.get('desktop-notice').textContent,
    'Windows 设置：通话 App 麦克风选「CABLE Output」，下方 AI 输出选「CABLE Input」即可。');
  assert.equal(elements.get('desktop-install-details').open,false);
  context.doctor.fallback_drivers=[];
  await run('loadDesktopHealth()');
  assert.equal(elements.get('desktop-install-details').open,true);
  console.log('Platform routing tips, concise installation details, driver readiness, and LAN guards passed.');

  assert.match(html, /id="voice-settings-key" type="password"/);
  const requestsLog = [];
  const openai = {configured:false, base_url:'', model:'gpt-realtime', voice:'marin'};
  const gemini = {configured:false, base_url:'', model:'gemini-live', voice:'Puck'};
  let settings = {openai, gemini, any_voice_ready:false};
  context.fetch = async (url, options) => {
    const body = options?.body ? JSON.parse(options.body) : undefined;
    requestsLog.push({url, body});
    if (url.endsWith('/test')) return {ok:true, json:async () => ({code:'ready'})};
    if (body) {
      settings = {...settings, gemini:{...gemini, configured:true, base_url:'wss://proxy.example/realtime'},
        any_voice_ready:true};
      return {ok:true, json:async () => ({...settings.gemini, any_voice_ready:true})};
    }
    return {ok:true, json:async () => settings};
  };
  await run('initVoiceSettings({any_voice_ready:false, desktop_local_allowed:false})');
  assert.equal(requestsLog.length,0);
  assert.equal(elements.get('voice-settings').hidden,false);
  assert.equal(elements.get('voice-settings-local').hidden,false);
  await run('initVoiceSettings({any_voice_ready:false, desktop_local_allowed:true})');
  assert.equal(elements.get('voice-settings').hidden,false);
  assert.equal(elements.get('voice-settings-toggle').hidden,false);
  assert.equal(elements.get('voice-settings-key').value,'');
  elements.get('voice-settings-provider').value = 'gemini';
  run('selectVoiceSettingsProvider()');
  elements.get('voice-settings-key').value = 'sentinel-ui-key';
  elements.get('voice-settings-url').value = 'wss://proxy.example/realtime';
  await run('saveVoiceSettings(true)');
  assert.deepEqual(requestsLog.slice(-2), [
    {url:'/api/console/settings', body:{provider:'gemini', api_key:'sentinel-ui-key', base_url:'wss://proxy.example/realtime'}},
    {url:'/api/console/settings/test', body:{provider:'gemini'}},
  ]);
  assert.equal(elements.get('voice-settings-key').value,'');
  assert.match(elements.get('voice-readiness').className,/\bok\b/);
  assert.match(elements.get('voice-settings-result').textContent,/握手成功/);
  assert.doesNotMatch(elements.get('voice-settings-result').textContent,/sentinel-ui-key/);
  await run('saveVoiceSettings(false)');
  assert.deepEqual(requestsLog.at(-1), {url:'/api/console/settings',body:{provider:'gemini'}});
  await run('initVoiceSettings({any_voice_ready:true, desktop_local_allowed:true})');
  assert.equal(elements.get('voice-settings').hidden,true);
  assert.equal(elements.get('voice-settings-provider').value,'gemini');
  run('setVoiceSettingsOpen(true)');
  assert.equal(elements.get('voice-settings-toggle').getAttribute('aria-expanded'),'true');
  assert.equal(elements.get('voice-settings-key').value,'');
  console.log('Voice settings local gate, guide state, save, probe, and password clearing passed.');

  // Verify desktop_voice engine catalog, options payload, and active virtual-mic tagging.
  const dvCatalog = [
    ...catalog,
    {id:'desktop_voice', name:'Desktop Voice Bridge', kind:'desktop_bridge', status:'ready', available:true,
     configured:true, default_model:'', default_voice:'', models:[], voices:[], option_schema:{type:'object'},
     capabilities:{duplex_audio:true,supports_barge_in:false,supports_speak_text:false,
                   requires_api_key:false,supported_nudge_scopes:[]}},
  ];
  context.dvCatalog = dvCatalog;
  context.sent.length = 0;
  run('ws.readyState=WebSocket.OPEN; sessionActive=false; renderCatalog(dvCatalog); document.getElementById("provider").value="desktop_voice"; populateProviderOptions("desktop_voice")');
  assert.equal(elements.get('desktop-voice-options').hidden, false);
  assert.equal(elements.get('btn-start').disabled, false);
  run('document.getElementById("dv-target").value = "Doubao"; document.getElementById("dv-playback").value = "AudioUse Voice Sink"; document.getElementById("dv-mute-capture").checked = true; startSession()');
  assert.equal(context.sent.at(-1).provider, 'desktop_voice');
  assert.deepEqual({...context.sent.at(-1).options}, {target:'Doubao', playback_device:'AudioUse Voice Sink', mute_capture:true});
  assert.equal(context.sent.at(-1).wait_for_answer, false);
  console.log('Desktop voice bridge console panel and start options passed.');
})().catch(error => {console.error(error); process.exitCode=1;});
