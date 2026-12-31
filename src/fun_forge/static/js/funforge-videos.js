/**
 * Videos: tap a picture, it plays, and it stays playing until it ends or a
 * grown-up stops it. See "Videos" in CLAUDE.md for the rules this keeps.
 */
(function () {
    'use strict';

    // Same kids, colours and order as Songs and Stories.
    var KIDS = [
        { name: 'Weston', color: '#7B1FA2', light: '#CE93D8', emoji: '💜' },
        { name: 'Rowan', color: '#1565C0', light: '#64B5F6', emoji: '💙' }
    ];
    var TURN_KEY = 'funforge_video_turn';
    var SPOT_KEY = 'funforge_video_spots';
    var BAR_MS = 4000;

    var $ = function (id) { return document.getElementById(id); };
    var player = $('vidPlayer'), video = $('vidEl'), bar = $('vidBar'), seek = $('vidSeek');
    var current = null;         // id of the open video, null when the grid is showing
    var startedLocked = true;
    var seeking = false;
    var swapping = false;       // the "Rowan's Turn!" screen is up
    var barTimer, nudgeTimer, lastSave = 0;

    function load(key, fallback) {
        try {
            var v = JSON.parse(localStorage.getItem(key));
            return v === null ? fallback : v;
        } catch (e) { return fallback; }
    }
    function save(key, value) {
        try { localStorage.setItem(key, JSON.stringify(value)); } catch (e) { /* not worth stopping for */ }
    }

    // ---- turns and tiles ----------------------------------------------------

    function turn() { return load(TURN_KEY, 0) === 1 ? 1 : 0; }

    function paint() {
        var parent = KidLock.isUnlocked(), kid = KIDS[turn()];
        $('vidPage').style.background = parent ? '' : kid.light;
        $('vidTurn').textContent = parent ? '⭐ Parent Mode'
            : kid.emoji + ' ' + kid.name + '\'s Turn: pick a video!';
        var spots = load(SPOT_KEY, {});
        document.querySelectorAll('.vid-tile').forEach(function (tile) {
            var spot = spots[tile.dataset.id], seen = tile.querySelector('.vid-seen');
            seen.hidden = !spot;
            if (spot) seen.firstElementChild.style.width = Math.min(100, 100 * spot / tile.dataset.duration) + '%';
        });
    }

    function nextTurn() {
        var next = 1 - turn(), kid = KIDS[next];
        save(TURN_KEY, next);
        swapping = true;
        var el = document.createElement('div');
        el.className = 'turn-swap-overlay turn-swap-visible';
        el.style.background = kid.light;
        el.innerHTML = '<div class="turn-swap-content"><div class="turn-swap-emoji">' + kid.emoji +
            '</div><div class="turn-swap-name" style="color:' + kid.color + '">' + kid.name + '\'s Turn!</div></div>';
        document.body.appendChild(el);
        setTimeout(function () { el.remove(); swapping = false; paint(); }, 2500);
    }

    // ---- playing ------------------------------------------------------------

    function keepScreenOn(on) {
        if (window.FunForge && typeof window.FunForge.keepScreenOn === 'function') window.FunForge.keepScreenOn(on);
    }

    function play() {
        var p = video.play();
        if (p) p.catch(function () { $('vidBig').hidden = false; });
    }

    function open(id) {
        if (current !== null || swapping) return;
        current = id;
        startedLocked = !KidLock.isUnlocked();
        var spot = load(SPOT_KEY, {})[id];
        video.src = '/videos/stream/' + id + (spot ? '#t=' + spot : '');
        player.hidden = false;
        // Something for Back to pop, so it can't leave the page (or close the app).
        history.pushState({ ffVideo: 1 }, '');
        // The app is already full screen; a plain browser has to be asked.
        var root = document.documentElement;
        if (!window.FunForge && root.requestFullscreen) root.requestFullscreen().catch(function () {});
        play();
        hideBar();
    }

    function saveSpot(done) {
        if (current === null) return;
        var spots = load(SPOT_KEY, {}), t = Math.floor(video.currentTime);
        // The first moments aren't worth resuming, and the credits aren't either.
        if (done || t < 30 || (video.duration && t > video.duration * 0.95)) {
            if (!done && !t) return;    // not loaded yet: keep the spot we had
            delete spots[current];
        } else {
            spots[current] = t;
        }
        save(SPOT_KEY, spots);
    }

    function close(done) {
        if (current === null) return;
        saveSpot(done);
        current = null;
        clearTimeout(barTimer);
        video.pause();
        video.removeAttribute('src');
        video.load();
        player.hidden = true;
        $('vidBig').hidden = true;
        keepScreenOn(false);
        if (document.fullscreenElement) document.exitFullscreen().catch(function () {});
        history.back();                 // drop the entry open() pushed
        if (startedLocked) {
            KidLock.lock();
            nextTurn();
        }
        paint();
    }

    function nudge() {
        $('vidNudge').classList.add('game-nudge-visible');
        clearTimeout(nudgeTimer);
        nudgeTimer = setTimeout(function () { $('vidNudge').classList.remove('game-nudge-visible'); }, 2200);
    }

    // ---- controls -----------------------------------------------------------

    function showBar() {
        bar.classList.add('vid-bar-visible');
        clearTimeout(barTimer);
        barTimer = setTimeout(function () {
            if (current !== null && !video.paused && !seeking) hideBar();
        }, BAR_MS);
    }

    function hideBar() {
        clearTimeout(barTimer);
        bar.classList.remove('vid-bar-visible');
        // The grown-up is done with the controls, so the way out shuts again.
        if (startedLocked && KidLock.isUnlocked() && !document.getElementById('pinOverlay')) KidLock.lock();
    }

    function grownUp(action) {
        KidLock.require(function () {
            if (current === null) return;   // it ended while the PIN was being typed
            action();
            if (current !== null) showBar();
        });
    }

    function clock(s) {
        s = Math.floor(s || 0);
        return Math.floor(s / 60) + ':' + String(s % 60).padStart(2, '0');
    }

    document.querySelectorAll('.vid-tile').forEach(function (tile) {
        tile.addEventListener('click', function () { open(tile.dataset.id); });
    });

    player.addEventListener('click', function (e) {
        if (e.target.closest('.vid-bar')) return;
        if (video.paused) { play(); return; }
        showBar();
    });

    $('vidExit').addEventListener('click', function () { grownUp(function () { close(false); }); });
    $('vidToggle').addEventListener('click', function () {
        if (video.paused) play(); else grownUp(function () { video.pause(); });
    });
    $('vidBack').addEventListener('click', function () { grownUp(function () { video.currentTime -= 10; }); });
    $('vidFwd').addEventListener('click', function () { grownUp(function () { video.currentTime += 10; }); });
    seek.addEventListener('input', function () { seeking = true; });
    seek.addEventListener('change', function () {
        var to = seek.value / 1000;
        seeking = false;
        grownUp(function () { if (video.duration) video.currentTime = to * video.duration; });
    });

    video.addEventListener('play', function () {
        $('vidBig').hidden = true;
        $('vidToggle').textContent = '⏸️';
        keepScreenOn(true);
        if (bar.classList.contains('vid-bar-visible')) showBar();
    });
    video.addEventListener('pause', function () {
        if (current === null || video.ended) return;
        $('vidBig').hidden = false;
        $('vidToggle').textContent = '▶️';
        keepScreenOn(false);
        saveSpot(false);
        showBar();
    });
    video.addEventListener('timeupdate', function () {
        if (current === null) return;
        if (!seeking && video.duration) seek.value = 1000 * video.currentTime / video.duration;
        $('vidTime').textContent = clock(video.currentTime) + ' / ' + clock(video.duration);
        if (Date.now() - lastSave > 5000) { lastSave = Date.now(); saveSpot(false); }
    });
    video.addEventListener('ended', function () { close(true); });
    video.addEventListener('error', function () {
        // A file this device can't play must not trap a kid on a black screen,
        // or cost them their turn.
        if (current === null || !video.getAttribute('src')) return;
        var wasLocked = startedLocked;
        startedLocked = false;
        close(false);
        if (wasLocked) KidLock.lock();
        $('vidTurn').textContent = '🙈 That one won\'t play. Pick another!';
    });

    window.addEventListener('popstate', function () {
        if (current === null) return;
        history.pushState({ ffVideo: 1 }, '');
        nudge();
    });
    document.addEventListener('visibilitychange', function () {
        if (document.hidden && current !== null) video.pause();
    });
    window.addEventListener('pagehide', function () { saveSpot(false); });

    KidLock.onChange(paint);
    paint();
})();
