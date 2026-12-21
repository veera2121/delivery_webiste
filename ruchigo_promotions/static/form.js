(() => {
  const form = document.getElementById('campaign-form');
  if (!form) return;
  const field = name => form.elements.namedItem(name);
  const slot = field('slot'), mode = field('mode'), plan = field('pricing_id');
  const quote = document.getElementById('quote');
  const fmt = n => new Intl.NumberFormat('en-IN', {style: 'currency', currency: 'INR'}).format(n / 100);
  const locations = () => [...form.querySelectorAll('.location-check:checked')].length;
  function refresh() {
    const rotation = mode.querySelector('option[value="rotation"]');
    rotation.disabled = slot.value === '1';
    if (rotation.disabled && mode.value === 'rotation') mode.value = 'exclusive';
    for (const opt of plan.options) {
      if (!opt.value) continue;
      opt.hidden = opt.dataset.slot !== slot.value || opt.dataset.mode !== mode.value;
      opt.disabled = opt.hidden;
    }
    if (plan.selectedOptions[0]?.disabled) plan.value = '';
    const opt = plan.selectedOptions[0];
    quote.textContent = opt?.value
      ? locations() + ' location(s) × ' + fmt(Number(opt.dataset.price)) + ' = ' + fmt(locations() * Number(opt.dataset.price))
      : 'Custom pricing — enter the agreed total amount.';
  }
  [slot, mode, plan, ...form.querySelectorAll('.location-check')].forEach(el => el.addEventListener('change', refresh));
  document.getElementById('apply_quote').addEventListener('click', () => {
    const opt = plan.selectedOptions[0];
    if (!opt?.value) return;
    field('amount').value = (Number(opt.dataset.price) * locations() / 100).toFixed(2);
    const start = field('starts_at').value;
    if (start) {
      // Treat datetime-local values as wall-clock IST without browser timezone shifts.
      const date = new Date(start + ':00Z');
      if (!Number.isNaN(date.getTime())) {
        date.setUTCDate(date.getUTCDate() + Number(opt.dataset.days));
        field('ends_at').value = date.toISOString().slice(0, 16);
      }
    }
  });
  refresh();

  let previewUrls = new Map();
  for (const input of form.querySelectorAll('input[type="file"]')) {
    input.addEventListener('change', () => {
      const box = document.getElementById('preview_' + input.id);
      if (!box) return;
      (previewUrls.get(input.id) || []).forEach(URL.revokeObjectURL);
      const urls = [];
      box.replaceChildren();
      for (const file of [...input.files].slice(0, 6)) {
        if (!['image/jpeg','image/png','image/webp'].includes(file.type)) continue;
        const image = document.createElement('img');
        const url = URL.createObjectURL(file);
        urls.push(url); image.src = url; image.alt = 'New image preview';
        box.append(image);
      }
      previewUrls.set(input.id, urls);
    });
  }
  const dialog = document.getElementById('offer_preview');
  const img = document.getElementById('offer_preview_image');
  const originalCover = img.getAttribute('src');
  const existingBanner = document.querySelector('#banner_image')?.closest('.upload')?.querySelector('.current-image')?.getAttribute('src');
  document.getElementById('open_preview').addEventListener('click', () => {
    const mapping = {business:'business_name',title:'title',headline:'headline',description:'description',address:'address',terms:'terms'};
    Object.entries(mapping).forEach(([id,name]) => document.getElementById('preview_'+id).textContent = field(name).value);
    document.getElementById('preview_dates').textContent = 'Valid until ' + field('ends_at').value.replace('T',' ') + ' IST';
    const src = previewUrls.get('cover_image')?.[0] || originalCover || previewUrls.get('banner_image')?.[0] || existingBanner;
    img.hidden = !src; if (src) img.src = src;
    const actions = document.getElementById('preview_contact_actions');
    actions.replaceChildren();
    for (const [name,label] of [['phone','Call'],['whatsapp','WhatsApp'],['website_url','Website'],['maps_url','Directions']]) {
      if (field(name).value.trim()) { const span = document.createElement('span'); span.className = 'btn'; span.textContent = label; actions.append(span); }
    }
    dialog.showModal();
  });
  document.getElementById('close_preview').addEventListener('click', () => dialog.close());
})();
