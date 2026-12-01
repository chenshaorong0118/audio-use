// Execute the actual console script against a minimal DOM/audio environment.
const fs = require('node:fs');
const vm = require('node:vm');
const assert = require('node:assert/strict');
const html = fs.readFileSync(process.argv[2], 'utf8');
const elements = new Map();
function element() {
  return {value:'auto_smart', disabled:false, textContent:'', children:[],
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
