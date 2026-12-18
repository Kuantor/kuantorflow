/* CSRF (#647): every fetch that changes something carries this page's token.
 *
 * Loaded in <head>, before any other script, so no call site can post without
 * it: the page's `fetch` is wrapped once, here, and every POST, PUT, PATCH or
 * DELETE to this site gets an `X-CSRF-Token` header from the
 * <meta name="csrf-token"> that base.html renders. A request to another origin
 * is left alone, so the token never leaves the site. Forms carry the same
 * token as a hidden field (`csrf_field()`), which this does not touch.
 */
(function () {
    "use strict";
    var meta = document.querySelector('meta[name="csrf-token"]');
    if (!meta || !window.fetch) { return; }
    var token = meta.getAttribute("content");
    var original = window.fetch;
    var SAFE = /^(GET|HEAD|OPTIONS|TRACE)$/i;

    window.fetch = function (input, init) {
        var isRequest = typeof Request !== "undefined" && input instanceof Request;
        var method = (init && init.method) || (isRequest ? input.method : "GET");
        var url = new URL(isRequest ? input.url : String(input), window.location.href);
        if (!SAFE.test(method) && url.origin === window.location.origin) {
            var headers = new Headers((init && init.headers) ||
                                      (isRequest ? input.headers : undefined));
            if (!headers.has("X-CSRF-Token")) { headers.set("X-CSRF-Token", token); }
            init = Object.assign({}, init, { headers: headers });
        }
        return original.call(window, input, init);
    };
}());
