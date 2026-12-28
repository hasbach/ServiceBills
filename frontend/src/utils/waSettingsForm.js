// The WhatsApp settings form holds the same template names and texts that the
// Message Templates screen changes, and Meta's approval can switch a template
// while the form is open. So the form sends only the ones changed in it, and
// takes over newer values for the ones that weren't.
const isMessageField = (key) => (key.startsWith('template_') && key !== 'template_language') || key.startsWith('deeplink_msg_');

export function waSettingsPayload(form, loaded) {
    return Object.fromEntries(Object.entries(form)
        .filter(([key, value]) => !isMessageField(key) || !(key in loaded) || value !== loaded[key]));
}

export function mergeWaMessageFields(form, loaded, fresh) {
    const next = { ...form };
    Object.keys(fresh).filter(isMessageField).forEach(key => {
        if (form[key] === loaded[key]) next[key] = fresh[key];
    });
    return next;
}
