// Among Arabic words "01 234 567" is displayed as "567 234 01", so phone
// numbers go without their spaces there (server: wa_messages._or_not_set).
export function shownValue(key, value, arabic) {
    const text = String(value ?? '').trim();
    return arabic && key.endsWith('_phone') ? text.replace(/(\d)[ .()-]+(?=\d)/g, '$1') : text;
}

// Fills a "send by hand" WhatsApp text. `values` are the variables this button
// knows (a row's message_fields plus its own); the business's details are
// already in the text (GET /whatsapp-settings/deeplink). A detail the customer
// doesn't have reads "not set", like in the automatic messages.
export function fillMessage(text, values) {
    const arabic = /[\u0600-\u06ff]/.test(String(text || ''));
    return String(text || '').replace(/\{([a-z_]+)\}/g, (whole, key) => {
        const value = values[key];
        if (value === undefined) return whole;
        return shownValue(key, value, arabic) || (arabic ? 'غير محدد' : 'not set');
    });
}

// Same format as the server's wa_messages.money.
export function money(amount, currency) {
    const n = Number(amount) || 0;
    const usd = !currency || currency === 'USD';
    const digits = usd || !Number.isInteger(n) ? 2 : 0;
    const text = n.toLocaleString('en-US', { minimumFractionDigits: digits, maximumFractionDigits: digits });
    return usd ? `$${text}` : `${text} ${currency}`;
}
