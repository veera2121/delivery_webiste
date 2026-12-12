importScripts('https://www.gstatic.com/firebasejs/10.7.0/firebase-app-compat.js');
importScripts('https://www.gstatic.com/firebasejs/10.7.0/firebase-messaging-compat.js');
firebase.initializeApp({
  apiKey: "AIzaSyClOOasdB7hnuKOdHDsK_j7yJE5kCxLs9g",
  authDomain: "ruchigo-20f31.firebaseapp.com",
  projectId: "ruchigo-20f31",
  storageBucket: "ruchigo-20f31.firebasestorage.app",
  messagingSenderId: "889647192427",
  appId: "1:889647192427:web:e10aa7e57070818cc1142e"
});
firebase.messaging().onBackgroundMessage(payload => {
 const d=payload.data||{}; if(d.type!=='customer_engagement') return;
 return self.registration.showNotification(d.title||'RucHiGo',{body:d.body||'',icon:'/static/icons/icon-192.png',tag:'engagement-'+d.notification_id,data:{url:'/notifications'}});
});
self.addEventListener('notificationclick',e=>{e.notification.close();e.waitUntil(clients.openWindow('/notifications'));});
