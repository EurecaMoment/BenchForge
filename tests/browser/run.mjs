/** Exercise the actual workbench React modules in an isolated headless browser. */
import assert from 'node:assert/strict';
import {createRequire} from 'node:module';
import {createServer} from 'node:http';
import {mkdtemp,readFile,writeFile,rm} from 'node:fs/promises';
import path from 'node:path';

const root=process.cwd();
const runtime=process.env.BENCHFORGE_THREEJS_RUNTIME || path.join(root,'.benchforge/runtime/threejs');
const require=createRequire(import.meta.url);
const puppeteer=require(process.env.BENCHFORGE_BROWSER_MODULES ?
  path.join(process.env.BENCHFORGE_BROWSER_MODULES,'puppeteer-core') :
  path.join(runtime,'node_modules/puppeteer-core'));
const bundle=await readFile(path.join(root,'logs/browser-workbench.bundle.js'));
const png=await readFile(path.join(root,'logs/browser-fixture.png'));
const requests=[];
const video=await readFile('logs/browser-video.webm');
let failures=0,videoFailures=0;
const server=createServer((request,response)=>{
  requests.push(request.url);
  response.setHeader('Cache-Control','no-store');
  if(request.url==='/'){
    response.setHeader('Content-Type','text/html;charset=utf-8');
    response.end('<!doctype html><html lang="en"><meta charset="utf-8"><title>BenchForge isolated browser tests</title><body><div id="root"></div><pre id="results"></pre><script src="/app.js"></script></body></html>');
  }else if(request.url==='/app.js'){
    response.setHeader('Content-Type','application/javascript');response.end(bundle);
  }else if(request.url==='/sensor.json'){
    response.setHeader('Content-Type','application/json');
    response.end(JSON.stringify({imu:'fixture-imu',samples:[{gx:0.1,gy:0,gz:0}]}));
  }else if(request.url==='/frame.json'){
    response.setHeader('Content-Type','application/json');
    response.end(JSON.stringify({frame_id:'native-frame',capture_type:'snapshot',
      image_size:{width:320,height:160},camera:{calibration_source:'current-native-camera',
        position_world_m:[1,2,3],K:[[240,0,160],[0,240,80],[0,0,1]]},visible_objects:[]}));
  }else if(request.url==='/retry.png' && failures++===0){
    response.writeHead(503);response.end('fixture first request fails');
  }else if(request.url==='/retry.webm' && videoFailures++===0){
    response.writeHead(503);response.end('fixture first video request fails');
  }else if(request.url?.endsWith('.webm')){
    response.setHeader('Content-Type','video/webm');response.end(video);
  }else if(request.url?.endsWith('.png')){
    response.setHeader('Content-Type','image/png');response.end(png);
  }else{response.writeHead(404);response.end();}
});
await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));
const profile=await mkdtemp('/dev/shm/benchforge-ui-test-');
let browser;
try{
  browser=await puppeteer.launch({
    executablePath:process.env.BENCHFORGE_BROWSER_EXECUTABLE || path.join(runtime,'edge/opt/microsoft/msedge/msedge'),
    userDataDir:profile,headless:true,pipe:true,timeout:15000,
    env:{...process.env,TMPDIR:profile,
      LD_LIBRARY_PATH:process.env.BENCHFORGE_BROWSER_EXECUTABLE ? process.env.LD_LIBRARY_PATH : path.join(runtime,'sysroot/usr/lib/x86_64-linux-gnu')},
    args:['--disable-background-networking','--disable-gpu'],
  });
  const page=await browser.newPage();
  await page.setViewport({width:1200,height:900});
  const pageErrors=[];
  page.on('pageerror',error=>pageErrors.push(error.message));
  await page.goto('http://127.0.0.1:'+server.address().port,{waitUntil:'load'});
  await page.waitForFunction('typeof window.runWorkbenchTests === "function"');
  const report={...await page.evaluate(()=>window.runWorkbenchTests()),
    requests,pageErrors,driver:'Headless browser real DOM; local fixture transport'};
  await writeFile('logs/browser-results.json',JSON.stringify(report,null,2));
  await page.screenshot({path:'logs/browser-results.png'});
  await writeFile('logs/browser-document.html',await page.content());
  console.log(JSON.stringify({passed:report.passed,failed:report.failed,
    react:report.react,browser:report.browser,pageErrors}));
  assert.equal(report.failed,0,JSON.stringify(report.results.filter(row=>!row.passed),null,2));
  assert.deepEqual(pageErrors,[]);
}finally{
  await browser?.close();
  server.closeAllConnections();
  await new Promise(resolve=>server.close(resolve));
  assert.ok(profile.startsWith('/dev/shm/benchforge-ui-test-'));
  await rm(profile,{recursive:true,force:true});
}
