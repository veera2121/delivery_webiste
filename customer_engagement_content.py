"""Day-wise promotional copy. UTC input; calendar rotation uses IST."""
from datetime import timedelta

# Monday through Sunday; four weekly variants per day.
MEAL_TITLES = {
8: [
["Monday blues? Tiffin first! 😋", "Monday కి టిఫిన్ తోనే స్టార్ట్! 😄", "Alarm won. Breakfast next! ⏰", "Good morning, hungry human! 😂"],
["Tuesday tiffin time! ☀️", "ఇడ్లీనా దోసెనా? 🤔", "Breakfast before business! 😎", "పొద్దున్నే ఆకలి పలకరించిందా? 😋"],
["Midweek munchies! 😋", "బుధవారం బుజ్జి బ్రేక్! 😄", "Your tummy called! 📞", "Coffee needs company! ☕"],
["Thursday, but make it tasty! 😎", "టిఫిన్ సంగతి చూద్దామా? 😋", "Morning mood: hungry! 😂", "Breakfast is a good idea! ☀️"],
["Fri-YAY breakfast! 🥳", "శుక్రవారం శుభోదయం! ☀️", "Weekend loading... tiffin first! 😜", "Friday fuel time! 😋"],
["Saturday snooze champion? 😂", "శనివారం టిఫిన్ ప్లాన్ ఏంటి? 🤔", "Lazy morning, happy tummy! 😋", "Weekend breakfast mode! 😎"],
["Sunday morning, no rush! ☀️", "ఆదివారం టిఫిన్ ఏంటి బాస్? 😄", "Sleep in, then eat well! 😋", "Sunday breakfast plans? 👀"]],
12: [
["Monday blues? Lunch helps! 😋", "Monday meetings కి lunch break! 😂", "Boss can wait. Lunch break! 😜", "ఆకలి ముందు Monday కూడా చిన్నదే! 😄"],
["Rice rice, baby! 🍚", "మధ్యాహ్నం భోజనం ప్లాన్ ఏంటి? 🤔", "Lunch is calling! 📞", "Tuesday tummy time! 😋"],
["Halfway to the weekend! 😎", "బుధవారం భోజనం చేద్దామా? 😋", "Midweek lunch break unlocked! 🔓", "Your stomach has a meeting! 😂"],
["Thursday lunch plot twist! 😜", "ఏం తిందాం బాస్? 🤔", "Lunch break > scrolling break! 😋", "A tasty Thursday sounds good! 😄"],
["Fri-YAY feast? 🥳", "శుక్రవారం భోజనం స్పెషల్ గా? 😋", "Weekend countdown, lunch first! ⏳", "Friday tummy celebration! 😎"],
["Kitchen ki holiday? 😜", "శనివారం సరదాగా భోజనం! 😋", "Saturday lunch plans? 👀", "Weekend mode: lunch! 😄"],
["Sunday chicken cravings? 🍗", "ఆదివారం చికెన్ తినాలనుందా? 🍗", "Sunday biryani mood? 😋", "ఆదివారం వంటగదికి సెలవా? 😜"]],
17: [
["Monday tea needs company! ☕", "టీ ఒక్కటేనా? పాపం టీ! 😂", "Snack break, please! 😋", "Monday munchies unlocked! 🔓"],
["Tuesday tea-time tales! ☕", "సాయంత్రం చిరుతిండి ఏంటి? 🤔", "Snack o’clock! ⏰", "A little crunchy break? 😋"],
["Midweek tea party? ☕", "టీతో పాటు ఏదైనా తిందామా? 😄", "Snack break beats screen break! 😜", "Wednesday munch mode! 😋"],
["Thursday tea is lonely! 😂", "సాయంత్రం ఆకలి మొదలైందా? 😋", "Tea + snacks = happiness! ☕", "Crunch time, not work time! 😎"],
["Friday snack celebration! 🥳", "వీకెండ్ ముందు చిన్న బ్రేక్! 😄", "Tea-time weekend preview! ☕", "Friday crunch cravings? 😋"],
["Saturday snack squad! 😎", "శనివారం స్నాక్స్ ప్లాన్? 🤔", "Tea break with a twist! ☕", "Weekend munchies calling! 📞"],
["Sunday tea-time chill! ☕", "ఆదివారం సాయంత్రం మజా! 😋", "Snack break before Monday! 😂", "Sunday crunch mood? 😄"]],
19: [
["Monday survived. Dinner next! 😎", "ఏం తిందాం? ఇదే పెద్ద సమస్య! 😂", "Dinner decision pending! 🤔", "Monday evening, tummy time! 😋"],
["Tuesday dinner dilemma? 🤔", "రాత్రి భోజనం ప్లాన్ ఏంటి? 😋", "Your tummy wants a vote! 😂", "Dinner before another episode! 📺"],
["Midweek dinner mood! 😎", "బుధవారం రాత్రి ఏం తిందాం? 🤔", "Half a week done! 🥳", "Dinner break, anyone? 😋"],
["Thursday dinner plot twist! 😜", "వంట చేయాలా? ఆర్డర్ చేయాలా? 😂", "Evening plans: eat well! 😋", "Dinner is calling again! 📞"],
["Friday night feast? 🥳", "శుక్రవారం రాత్రి స్పెషల్ ఏంటి? 😋", "Movie night needs dinner! 📺", "Weekend starts with dinner! 😎"],
["Saturday night cravings? 👀", "శనివారం రాత్రి సరదాగా భోజనం! 😄", "Dinner and chill? 😎", "Kitchen holiday tonight? 😜"],
["Sunday dinner, Monday later! 😂", "ఆదివారం రాత్రి ఏం తిందాం? 🤔", "Sunday chicken mood again? 🍗", "Weekend finale: dinner! 😋"]]}
MEAL_BODIES = ["Explore today’s available food on RucHiGo. 😋", "ఈరోజు అందుబాటులో ఉన్న వంటకాలు RucHiGo లో చూడండి!", "Open RucHiGo and pick something you love. 💚", "ఆకలికి చిన్న బ్రేక్ ఇవ్వండి! RucHiGo ఓపెన్ చేయండి."]

OTHER = {'nearby': ('Food orders are happening near you. Explore RucHiGo.', 'మీ దగ్గర ఫుడ్ ఆర్డర్లు జరుగుతున్నాయి. RucHiGo లో చూడండి.', ['Food buzz near you! 👀', 'మీ ఏరియాలో ఫుడ్ సందడి! 😋', 'Local food mood activated! 😎', 'Nearby orders are rolling! 🍽️', 'ఆకలి పలకరించిందా? 😄'], 25), 'abandoned': ('Your saved cart is waiting. Review it before ordering.', 'మీ కార్ట్ లో ఉన్న ఐటమ్స్ మరోసారి చూడండి.', ['Your cart misses you! 🥺', 'కార్ట్ నిన్ను మర్చిపోలేదు! 😂', 'Cart cliffhanger! 👀', 'Your cart says hello! 👋', 'ఏంటి బాస్, కార్ట్ సంగతి? 😜'], 20), 'offers': ('Explore current offers. Terms and availability apply.', 'ప్రస్తుత ఆఫర్లు చూడండి. నిబంధనలు వర్తిస్తాయి.', ['Tummy happy, wallet happy! 😋', 'ఆఫర్ ఉందంటే చూడాల్సిందే! 😄', 'Deal detective mode! 🔎', 'Food + savings? Yes please! 😎', 'రుచితో పాటు ఆదా! 💚'], 20), 'inactive': ('Explore what is available on RucHiGo today.', 'మళ్ళీ RucHiGo లో కలుద్దామా? 💚', ['Long time, no food chat! 👋', 'ఏంటి బాస్, కనిపించడం లేదు! 👀', 'Hello again, foodie! 😄', 'Remember us? 💚', 'మమ్మల్ని మర్చిపోయారా? 🥺'], 20), 'wallet-expiry': ('Check your rewards for credits expiring soon.', 'మీ RucHiGo Cash గడువు ముగిసేలోపు రివార్డ్స్ చూడండి.', ['Cash countdown! ⏳', 'మీ RucHiGo Cash గుర్తుందా? 💸', 'Wallet reminder! 👀', 'రివార్డ్స్ సంగతి చూద్దామా? 😄', 'Your credits need attention! 💚'], 15)}

# Distinct copy combinations rotate on the IST calendar, not on worker retries.
def notification_copy(key, now, title, body):
    kind = key.split(':', 1)[0]
    day = (now + timedelta(hours=5, minutes=30)).date()
    week = (day.toordinal() - 1) // 7
    if kind == 'meal':
        hour = int(key.rsplit(':', 1)[1])
        if hour not in MEAL_TITLES:
            return title, body
        i = week % 4
        new_body = MEAL_BODIES[(day.weekday() + i) % 4]
        if body.startswith('Explore the menu at '):
            new_body += ' ' + body
        return MEAL_TITLES[hour][day.weekday()][i], new_body[:500]
    if kind not in OTHER:
        return title, body
    en, te, titles, count = OTHER[kind]
    i = day.toordinal() % count
    t = titles[i % len(titles)]
    suffix = ['',' ✨',' 💚',' 😊',' 🙌'][i // len(titles)]
    new_body = te if i % 2 else en
    if kind == 'offers':
        new_body += ' ' + body
    return (t + suffix)[:120], new_body[:500]
