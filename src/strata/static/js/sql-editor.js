/* SQL editors: attach CodeMirror to every textarea.sql-editor, on the page and in
   whatever an htmx swap brings (htmx.onLoad; once per textarea, S10).
   Each change is saved back to the textarea at once, so an htmx request that
   includes it (e.g. "Preview rendered script", an in-place Save) sends what is on
   screen. The theme follows the site's data-theme attribute (set by app.js / the
   FOUC guard in base.html). */
(function () {
    if (typeof CodeMirror === 'undefined' || typeof htmx === 'undefined') return;

    function themeFor() {
        return document.documentElement.getAttribute('data-theme') === 'dark'
            ? 'material-darker' : 'default';
    }

    var editors = [];
    new MutationObserver(function () {
        var theme = themeFor();
        editors.forEach(function (cm) { cm.setOption('theme', theme); });
    }).observe(document.documentElement, { attributes: true, attributeFilter: ['data-theme'] });

    htmx.onLoad(function (root) {
        var areas = root.matches && root.matches('textarea.sql-editor')
            ? [root] : root.querySelectorAll('textarea.sql-editor');
        Array.prototype.forEach.call(areas, function (ta) {
            if (ta.dataset.editor) return; // already attached
            ta.dataset.editor = 'codemirror';
            var cm = CodeMirror.fromTextArea(ta, {
                mode: 'text/x-sql',
                lineNumbers: true,
                indentUnit: 2,
                indentWithTabs: false,
                theme: themeFor(),
            });
            cm.on('change', function () { cm.save(); });
            editors.push(cm);
        });
    });
})();
