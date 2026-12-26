/* Dedicated Flutter customer browser worker. Do not register at root scope. */
function safeData(payload) {
  const data=payload?.data||payload?.FCM_MSG?.data||payload||{};
  const clean={};
  for(const k of ["type","route","order_db_id","notification_id","order_id","status"])
    if(data[k]!=null)clean[k]=String(data[k]).slice(0,100);
  return clean;
}
// Register before Firebase's built-in click handler. No external target URL
// or customer contact details are accepted from the notification payload.
self.addEventListener("notificationclick",event=>{
  event.stopImmediatePropagation(); event.notification.close();
  const data=safeData(event.notification.data?.rg||event.notification.data||{});
  event.waitUntil((async()=>{
    const all=await clients.matchAll({type:"window",includeUncontrolled:true});
    const client=all.find(c=>new URL(c.url).origin===self.location.origin&&new URL(c.url).pathname.startsWith("/customer-app/"));
    if(client){await client.focus();client.postMessage({type:"RG_NOTIFICATION_TAP",payload:data});return;}
    const url=new URL("/customer-app/",self.location.origin);
    if(/^\d{1,18}$/.test(data.order_db_id||""))url.searchParams.set("rg_order",data.order_db_id);
    if(/^\d{1,18}$/.test(data.notification_id||""))url.searchParams.set("rg_notice",data.notification_id);
    await clients.openWindow(url.href);
  })());
});
importScripts("https://www.gstatic.com/firebasejs/10.7.0/firebase-app-compat.js");
importScripts("https://www.gstatic.com/firebasejs/10.7.0/firebase-messaging-compat.js");
firebase.initializeApp(RG_FIREBASE);
firebase.messaging().onBackgroundMessage(payload=>{
  // Notification messages may be auto-displayed by FCM. Only display
  // data-only messages here, avoiding a second notification.
  if(payload.notification)return;
  return self.registration.showNotification("RucHiGo",{
    body:"You have a new update. Open RucHiGo to view it.",
    icon:"/customer-app/icons/Icon-192.png",data:{rg:safeData(payload.data)}
  });
});
