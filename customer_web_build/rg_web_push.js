/* Own service worker scope; does not replace the legacy PWA/FCM workers. */
(() => {
  "use strict";
  let ready=null, app=null, messaging=null, registration=null, callback=null;
  function script(url) {return new Promise((resolve,reject)=>{
    const el=document.createElement("script");el.src=url;el.onload=resolve;el.onerror=reject;document.head.append(el);
  });}
  function waitActive(reg) {
    if(reg.active)return Promise.resolve();
    return new Promise((resolve,reject)=>{
      let timer=setTimeout(()=>reject(Error("Push service worker did not activate")),15000);
      const worker=reg.installing||reg.waiting;
      if(!worker){clearTimeout(timer);reject(Error("Service worker unavailable"));return;}
      worker.addEventListener("statechange",()=>{
        if(worker.state==="activated"){clearTimeout(timer);resolve();}
        else if(worker.state==="redundant"){clearTimeout(timer);reject(Error("Service worker failed"));}
      });
    });
  }
  async function setup(){
    if(ready)return ready;
    ready=(async()=>{
      if(!window.isSecureContext||!("Notification" in window)||!("serviceWorker" in navigator))throw Error("Browser push requires a supported HTTPS browser.");
      const response=await fetch("/api/customer-web/capabilities",{credentials:"same-origin",cache:"no-store"});
      const data=await response.json();
      if(!response.ok||!data.push_enabled||!data.firebase||!data.vapid_key)throw Error("Browser push is not configured.");
      if(!window.firebase?.initializeApp) await script("https://www.gstatic.com/firebasejs/10.7.0/firebase-app-compat.js");
      if(!window.firebase?.messaging) await script("https://www.gstatic.com/firebasejs/10.7.0/firebase-messaging-compat.js");
      app=window.firebase.apps.find(a=>a.name==="ruchigo-flutter-web")||window.firebase.initializeApp(data.firebase,"ruchigo-flutter-web");
      if(!await window.firebase.messaging.isSupported())throw Error("Notifications not supported.");
      registration=await navigator.serviceWorker.register("/customer-web-push-sw.js",{scope:"/customer-web-push/"});
      await waitActive(registration);
      messaging=app.messaging();
      messaging.onMessage(payload=>{
        // Foreground alerts use the same worker (and inbox refresh signal).
        if(callback)callback("message",JSON.stringify(payload.data||{}));
        if(Notification.permission==="granted"){
          registration.showNotification(payload.notification?.title||payload.data?.title||"RucHiGo",{
            body:payload.notification?.body||payload.data?.body||"You have an update.",
            icon:"/customer-app/icons/Icon-192.png",
            data:{rg:payload.data||{}}
          }).catch(()=>{});
        }
      });
      return data;
    })().catch(e=>{ready=null;throw e;});
    return ready;
  }
  navigator.serviceWorker?.addEventListener("message",e=>{
    if(e.data?.type==="RG_NOTIFICATION_TAP"&&callback)callback("tap",JSON.stringify(e.data.payload||{}));
  });
  async function token(){if(!("Notification" in window)||Notification.permission!=="granted")return "";
    const cfg=await setup();return await messaging.getToken({vapidKey:cfg.vapid_key,serviceWorkerRegistration:registration})||"";
  }
  window.RucHiGoWebPush={
    permission:()=>("Notification" in window)?Notification.permission:"denied",
    listen(fn){callback=fn;},
    // Initiate permission synchronously from user's tap, not from background startup.
    async request(){
      if(!("Notification" in window))return "denied";
      const permission=await Notification.requestPermission();
      if(permission==="granted")await setup();
      return permission;
    },
    token,
    async remove(){ if(messaging)await messaging.deleteToken(); else if(ready){await ready;await messaging.deleteToken();} },
    async refresh(){await setup();await messaging.deleteToken();return await token();}
  };
})();
