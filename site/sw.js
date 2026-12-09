// 바탕화면 앱 설치용 최소 서비스 워커 (2026-12-09): 페이지 이동만 네트워크로 받고, 끊겼을 때 안내 한 줄
self.addEventListener('install',function(e){self.skipWaiting();});
self.addEventListener('activate',function(e){e.waitUntil(self.clients.claim());});
self.addEventListener('fetch',function(e){
  if(e.request.mode!=='navigate')return;
  e.respondWith(fetch(e.request).catch(function(){
    return new Response('<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><p style="font:16px sans-serif;padding:24px">인터넷에 연결되면 지도가 열려요.</p>',{headers:{'Content-Type':'text/html; charset=utf-8'}});
  }));
});
