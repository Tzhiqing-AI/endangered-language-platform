(function() {
    if (typeof AMap === 'undefined') {
        document.getElementById('languageMap').innerHTML =
            '<div class="d-flex align-items-center justify-content-center h-100 text-muted" style="min-height:420px;">地图组件未加载，请检查网络或配置 AMAP_JS_KEY</div>';
        return;
    }
    // 语言数据 - 由后端 json_script 安全序列化
    var languages = JSON.parse(document.getElementById('map-data').textContent || '[]');
    // 全库收录总数（含无坐标、未上图的记录），用于解释三档合计与总数的差
    var totalLanguages = parseInt(
        document.getElementById('languageMap').getAttribute('data-total-languages'), 10);
    if (!isFinite(totalLanguages) || totalLanguages < 0) {
        totalLanguages = languages.length;
    }

    // 风险口径元信息：三档标签/颜色 + 校准状态，随快照只下发一次
    var riskMeta = {};
    var riskMetaEl = document.getElementById('map-risk-meta');
    if (riskMetaEl) {
        try {
            riskMeta = JSON.parse(riskMetaEl.textContent || '{}') || {};
        } catch (e) {
            riskMeta = {};
        }
    }
    // 分档界以 riskMeta.threshold 为准（比例 0.5 展示为 50），模板不再硬编码
    (function syncRiskThreshold() {
        var el = document.getElementById('riskThresholdText');
        var threshold = Number(riskMeta.threshold);
        if (!el || !isFinite(threshold)) return;
        el.textContent = String(threshold > 0 && threshold <= 1
            ? Math.round(threshold * 100)
            : threshold);
    })();
    var RISK_TIERS = riskMeta.tiers || {
        low: { label: '低风险', color: '#10b981' },
        medium: { label: '中风险', color: '#f59e0b' },
        high: { label: '高风险', color: '#dc2626' }
    };

    // 视口接口返回的点是新的对象副本，不能再用 languages.indexOf 取全局下标，
    // 统一走 id -> 全局下标映射，保证点击视口标记仍能高亮右侧列表项
    var languageIndexById = Object.create(null);
    languages.forEach(function(lang, index) {
        if (lang && lang.id !== undefined && lang.id !== null) {
            languageIndexById[lang.id] = index;
        }
    });

    function languageIndexOf(lang) {
        if (lang && lang.id !== undefined && lang.id !== null &&
            languageIndexById[lang.id] !== undefined) {
            return languageIndexById[lang.id];
        }
        return languages.indexOf(lang);
    }

    var dangerColors = {
        '不安全': '#f59e0b',
        '危险': '#f97316',
        '濒危': '#ef4444',
        '垂危': '#dc2626',
        '灭绝': '#991b1b',
        '复苏': '#14b8a6',
        '安全': '#10b981',
        '未分类': '#64748b'
    };

    var dangerWeights = {
        '不安全': 0.2,
        '危险': 0.4,
        '濒危': 0.6,
        '垂危': 0.8,
        '灭绝': 1.0,
        '复苏': 0.1,
        '安全': 0.05,
        '未分类': 0.05
    };

    // 初始化地图：resizeEnable 让 AMap 监听容器尺寸变化；
    // 配合下方的“画布尺寸同步”机制，共同保证地图始终铺满容器
    var MAP_OPTIONS = {
        zoom: 4,
        mapStyle: 'amap://styles/normal',
        center: [105.200213, 36.076518],
        viewMode: '2D',
        resizeEnable: true
    };

    var map = new AMap.Map('languageMap', MAP_OPTIONS);

    // 保留底图与道路，并开启 point 图层以显示地名/POI 注记（三维楼块 building 仍关闭）
    map.setFeatures(['bg', 'road', 'point']);
    map.on('complete', scheduleMapResize);
    // 聚合模式的视口取数：建图后立即绑定，moveend/zoomend 触发
    bindViewportEvents(map);

    var markers = [];
    var currentFilter = 'all';
    var searchTerm = '';
    var heatmapLayer = null;
    var currentClusterer = null;
    var activeMarker = null;
    var currentViewMode = 'marker';
    var heatmapRenderSeq = 0;
    var clusterRenderSeq = 0;
    var resizeTimer = null;
    var mapSyncFails = 0;

    // 聚合模式的视口点集：默认等于全量，moveend/zoomend 后按 bbox 替换。
    // 仅聚合走视口取数；热力图与普通标记点继续使用全量 languages。
    var clusterViewportLanguages = languages;
    var viewportRequestSeq = 0;
    var viewportDebounceTimer = null;
    // 视口跨度达到该经度值（≈全球视图）时不再请求，直接用全量
    var VIEWPORT_FULL_SPAN = 330;
    var VIEWPORT_DEBOUNCE = 260;

    // 超过该数量时密集点自动聚合，避免低缩放级别下点位堆叠
    var CLUSTER_THRESHOLD = 260;

    // 语言列表分页渲染：首屏只建前 N 条，其余点击“加载更多”追加
    var LIST_PAGE_SIZE = 200;
    var listRenderItems = [];
    var listRenderOffset = 0;

    // 风险三档：标签与颜色来自后端 riskMeta（与详情页、预警榜同一口径），
    // 圆点尺寸只在前端按档位递增，不再依赖旧的 riskLabel / riskScore。
    var RISK_TIER_ORDER = ['low', 'medium', 'high'];
    var RISK_TIER_RANK = { low: 0, medium: 1, high: 2 };
    var RISK_TIER_SIZE = { low: 9, medium: 11, high: 14 };
    var RISK_UNKNOWN_STYLE = { color: '#64748b', size: 10 };

    function riskTierInfo(lang) {
        var tier = lang && lang.riskTier;
        var meta = RISK_TIERS[tier];
        if (!meta) return null;
        return {
            key: tier,
            label: meta.label,
            color: meta.color,
            size: RISK_TIER_SIZE[tier] || 10
        };
    }

    function hasRiskProb(lang) {
        if (!lang) return false;
        var value = lang.riskProbPct;
        return value !== null && value !== undefined && isFinite(Number(value));
    }

    function riskPctText(lang) {
        return Number(lang.riskProbPct).toFixed(1) + '%';
    }

    // 校准不可用时只显示“未校准”标记，不隐藏风险图层也不报错
    function calibrationStatusText() {
        var cal = riskMeta.calibration || {};
        if (!cal.applied) {
            return {
                applied: false,
                text: '未校准 · ' + (cal.reason || '校准文件缺失')
            };
        }
        var temperature = cal.temperature;
        return {
            applied: true,
            text: '已校准（温度缩放' +
                (temperature !== null && temperature !== undefined ? ' T=' + temperature : '') + '）'
        };
    }

    // 与详情页一致的弹窗文案：三档标签 + 高危概率 P(≥高危)；未校准时追加标记
    function buildRiskDetailText(lang) {
        if (!hasRiskProb(lang)) return '暂无预测';
        var tierInfo = riskTierInfo(lang);
        var text = (tierInfo ? tierInfo.label + ' · ' : '') +
            '高危概率 ' + riskPctText(lang);
        if (!calibrationStatusText().applied) text += ' · 未校准';
        return text;
    }

    // ===== 画布尺寸同步（右侧白块的核心修复） =====
    // AMap 1.4 没有公开的 resize()，它靠塞进容器的一个 <object> 监听器感知容器尺寸变化。
    // 一旦该监听器未触发或失效，画布会停留在旧尺寸：右侧露出 AMap 内部白底，
    // 画布之外的语言点也一并被裁掉，看起来就像“点位不对应坐标”。
    // 这里做三层兜底：主动通知监听器 -> 微调容器触发原生 resize -> 连续失败则重建地图。

    function isMapSizeInSync() {
        var el = document.getElementById('languageMap');
        if (!el || !map) return true;
        try {
            var size = map.getSize();
            return Math.abs(size.width - el.clientWidth) < 2 &&
                Math.abs(size.height - el.clientHeight) < 2;
        } catch (e) {
            return true;
        }
    }

    function resizeMap() {
        if (!map) return;
        // map.resize() 是 AMap 2.0 的 API，1.4 下先探测再调用
        if (typeof map.resize === 'function') {
            try { map.resize(); } catch (e) { }
        }
        // AMap 1.4 的 resizeEnable 会在地图容器内插入 <object>，
        // 其 contentWindow 上挂着高德的 resize 监听器，主动派发事件让它重新量尺寸
        var el = document.getElementById('languageMap');
        var obj = el ? el.querySelector('object') : null;
        if (obj && obj.contentDocument && obj.contentDocument.defaultView) {
            try { obj.contentDocument.defaultView.dispatchEvent(new Event('resize')); } catch (e) { }
        }
    }

    // 兜底：把容器宽度微调 2px 再还原，强制 <object> 触发原生 resize 事件
    function nudgeMapContainer() {
        var el = document.getElementById('languageMap');
        if (!el) return;
        try {
            var prev = el.style.width;
            el.style.width = (el.clientWidth - 2) + 'px';
            void el.offsetWidth; // 强制回流
            el.style.width = prev || '';
        } catch (e) { }
    }

    function syncMapSize() {
        if (!map || typeof AMap === 'undefined') return;
        if (isMapSizeInSync()) {
            mapSyncFails = 0;
            return;
        }
        mapSyncFails++;
        resizeMap();
        nudgeMapContainer();
        // 通知/微调后 300ms 复查；连续三次不同步说明监听器已失效，销毁重建地图实例
        setTimeout(function() {
            if (!map || isMapSizeInSync()) {
                mapSyncFails = 0;
                return;
            }
            mapSyncFails++;
            if (mapSyncFails >= 3) {
                mapSyncFails = 0;
                recreateMap();
            }
        }, 300);
    }

    function scheduleMapResize() {
        if (resizeTimer) clearTimeout(resizeTimer);
        resizeTimer = setTimeout(syncMapSize, 150);
    }

    // 最后手段：销毁后在同一容器内重建地图，保留当前视野并重渲染图层
    function recreateMap() {
        var center = null, zoom = null;
        try {
            center = map.getCenter();
            zoom = map.getZoom();
        } catch (e) { }
        try { map.destroy(); } catch (e) { }
        // 清掉所有引用旧地图实例的图层缓存，避免往已销毁的地图上挂载
        heatmapLayer = null;
        currentClusterer = null;
        markers = [];
        map = new AMap.Map('languageMap', MAP_OPTIONS);
        map.setFeatures(['bg', 'road', 'point']);
        map.on('complete', scheduleMapResize);
        // 新实例必须重新绑定，否则重建后 moveend/zoomend 不再触发视口取数
        bindViewportEvents(map);
        try {
            if (center && zoom !== null) {
                map.setZoomAndCenter(zoom, [center.lng, center.lat]);
            } else {
                map.setZoomAndCenter(MAP_OPTIONS.zoom, MAP_OPTIONS.center);
            }
        } catch (e) { }
        renderCurrentView();
    }

    window.addEventListener('resize', scheduleMapResize);
    window.addEventListener('orientationchange', scheduleMapResize);
    if (window.ResizeObserver) {
        new ResizeObserver(scheduleMapResize).observe(document.getElementById('languageMap'));
    }
    // 定期体检：字体加载、侧栏晚渲染等导致的容器变化可能逃过事件监听
    setInterval(syncMapSize, 2000);
    setTimeout(syncMapSize, 300);
    setTimeout(syncMapSize, 1200);
    setTimeout(syncMapSize, 4000);

    // 当前筛选 + 搜索后的语言集合
    function getFilteredLanguages() {
        return languages.filter(function(lang) {
            if (currentFilter !== 'all' && lang.endangerment !== currentFilter) return false;
            if (searchTerm && !lang.name.toLowerCase().includes(searchTerm.toLowerCase())) return false;
            return true;
        });
    }

    // 清空当前地图上的所有图层，避免不同视图叠加
    function clearMapLayers() {
        // 使尚未完成的异步插件回调失效
        clusterRenderSeq++;

        if (currentClusterer) {
            currentClusterer.setMap(null);
            currentClusterer = null;
        }

        if (markers.length) {
            map.remove(markers);
            markers = [];
        }

        if (heatmapLayer) {
            heatmapLayer.hide();
        }
    }

    // 构建标记点：用与图例一致的彩色圆点替代默认蓝色图钉
    function buildMarkers(list) {
        var result = [];

        list.forEach(function(lang) {
            var index = languageIndexOf(lang);
            var color = dangerColors[lang.endangerment] || '#64748b';
            var markerOptions = {
                position: new AMap.LngLat(lang.longitude, lang.latitude),
                title: lang.name,
                extData: index,
                content: '<div style="width:14px;height:14px;border-radius:50%;background:' + color +
                    ';border:2px solid #fff;box-shadow:0 1px 4px rgba(15,23,42,.35);"></div>',
                offset: new AMap.Pixel(-9, -9),
                zIndex: 120
            };

            var marker = new AMap.Marker(markerOptions);
            marker.on('click', function() {
                showLanguageDetail(lang);
                highlightListItem(index);
            });
            result.push(marker);
        });

        return result;
    }

    // 聚合气泡：显示聚合数量，避免仅用纯色圆点无法判断密度
    function renderClusterMarker(context) {
        var count = context.count;
        var size = count >= 1000 ? 54 : count >= 100 ? 48 : count >= 10 ? 42 : 34;
        var el = document.createElement('div');
        el.style.cssText = 'width:' + size + 'px;height:' + size + 'px;line-height:' + size + 'px;' +
            'border-radius:50%;background:rgba(15,118,110,.94);border:3px solid #fff;' +
            'color:#fff;font-weight:700;text-align:center;font-size:' + Math.round(size * 0.34) + 'px;' +
            'box-shadow:0 3px 10px rgba(15,23,42,.28);';
        el.textContent = count;
        context.marker.setContent(el);
        if (typeof context.marker.setAnchor === 'function') {
            context.marker.setAnchor('center');
        }
    }

    // 聚合组件不可用时的兜底上限，避免一次性把三千多个 marker 塞进地图卡死
    var CLUSTER_FALLBACK_LIMIT = 300;
    // 插件异步加载的超时上限：加载失败时回调不会触发，必须自己兜底
    var CLUSTER_PLUGIN_TIMEOUT = 5000;
    var clusterPluginTimer = null;

    // reason: 'timeout'（5 秒未回调） / 'unavailable'（回调抛错或插件缺失）
    function showClusterFallbackNotice(shown, total, reason) {
        var container = document.querySelector('.map-container');
        if (!container) return;
        var el = document.getElementById('mapFallbackNotice');
        if (!el) {
            el = document.createElement('div');
            el.id = 'mapFallbackNotice';
            el.className = 'map-fallback-notice';
            container.appendChild(el);
        }
        var reasonText = reason === 'timeout'
            ? '聚合插件加载超时（5 秒未响应）'
            : '聚合插件不可用';
        el.textContent = reasonText + '，仅显示前 ' + shown + ' / ' + total + ' 个点位';
        el.style.display = 'block';
    }

    function hideClusterFallbackNotice() {
        var el = document.getElementById('mapFallbackNotice');
        if (el) el.style.display = 'none';
    }

    // 聚合加载失败：只渲染前 N 个点并给出提示，保证页面仍可交互
    function addClusterFallback(markerList, reason) {
        map.add(markerList.slice(0, CLUSTER_FALLBACK_LIMIT));
        showClusterFallbackNotice(
            Math.min(markerList.length, CLUSTER_FALLBACK_LIMIT),
            markerList.length,
            reason
        );
    }

    // 统一聚合入口：异步加载插件期间若视图已切换，则丢弃本次回调；
    // 5 秒内没回调按超时兜底，避免脚本加载失败时地图一屏空白
    function addClusterLayer(markerList, gridSize, maxZoom, renderFn) {
        var seq = clusterRenderSeq;
        var settled = false;

        if (clusterPluginTimer) {
            clearTimeout(clusterPluginTimer);
            clusterPluginTimer = null;
        }

        function settle(reason) {
            if (settled) return;
            settled = true;
            if (clusterPluginTimer) {
                clearTimeout(clusterPluginTimer);
                clusterPluginTimer = null;
            }
            // 视图已切换：由新一次渲染负责，旧点集不再兜底
            if (seq !== clusterRenderSeq) return;
            addClusterFallback(markerList, reason);
        }

        clusterPluginTimer = setTimeout(function() {
            clusterPluginTimer = null;
            settle('timeout');
        }, CLUSTER_PLUGIN_TIMEOUT);

        try {
            map.plugin('AMap.MarkerClusterer', function() {
                // 超时兜底已经接管，迟到的回调直接丢弃
                if (settled) return;
                settled = true;
                if (clusterPluginTimer) {
                    clearTimeout(clusterPluginTimer);
                    clusterPluginTimer = null;
                }
                if (seq !== clusterRenderSeq) return;
                try {
                    if (typeof AMap === 'undefined' || typeof AMap.MarkerClusterer !== 'function') {
                        addClusterFallback(markerList, 'unavailable');
                        return;
                    }
                    currentClusterer = new AMap.MarkerClusterer(map, markerList, {
                        gridSize: gridSize,
                        maxZoom: maxZoom,
                        averageCenter: true,
                        minClusterSize: 2,
                        renderClusterMarker: renderFn || renderClusterMarker
                    });
                    hideClusterFallbackNotice();
                } catch (err) {
                    addClusterFallback(markerList, 'unavailable');
                }
            });
        } catch (e) {
            settle('unavailable');
        }
    }

    // 聚合模式使用的点集：在视口子集上应用当前筛选/搜索
    function getClusterLanguages() {
        return clusterViewportLanguages.filter(function(lang) {
            if (currentFilter !== 'all' && lang.endangerment !== currentFilter) return false;
            if (searchTerm && !lang.name.toLowerCase().includes(searchTerm.toLowerCase())) return false;
            return true;
        });
    }

    // 标记点模式：数量较多时自动聚合，放大后自动展开为单个彩色点。
    // 只有“进入聚合分支”时才改用视口点集；普通标记点与搜索命中仍用全量，
    // 保证标记模式行为与改动前完全一致。
    function renderMarkers() {
        clearMapLayers();

        var fullFiltered = getFilteredLanguages();
        var useCluster = fullFiltered.length > CLUSTER_THRESHOLD;
        // 搜索词非空时必须用全量，否则命中结果可能不在当前视口内而“消失”
        var filtered = (useCluster && !searchTerm) ? getClusterLanguages() : fullFiltered;
        markers = buildMarkers(filtered);

        if (useCluster) {
            addClusterLayer(markers, 55, 16);
        } else if (markers.length) {
            map.add(markers);
        }

        updateList();
        updateStats();
        scheduleMapResize();
    }

    // 当前视口的 bbox 字符串；视口覆盖全球时返回 null（直接用全量）
    function currentViewportBbox() {
        if (!map || typeof map.getBounds !== 'function') return null;
        var bounds;
        try {
            bounds = map.getBounds();
        } catch (e) {
            return null;
        }
        if (!bounds) return null;
        var sw = bounds.getSouthWest();
        var ne = bounds.getNorthEast();
        var minLng = Number(sw.getLng());
        var maxLng = Number(ne.getLng());
        var minLat = Number(sw.getLat());
        var maxLat = Number(ne.getLat());
        if (!isFinite(minLng) || !isFinite(maxLng) || !isFinite(minLat) || !isFinite(maxLat)) {
            return null;
        }
        if (maxLng - minLng >= VIEWPORT_FULL_SPAN) return null;
        return [minLng, minLat, maxLng, maxLat].map(function(value) {
            return value.toFixed(4);
        }).join(',');
    }

    // 聚合模式下按视口取数：服务端裁剪后返回点集，回来只重建聚合图层
    function requestClusterViewport() {
        if (currentViewMode !== 'marker' || searchTerm) return;
        // 只有进入聚合分支才按视口取数；普通标记点模式仍用全量，避免无谓请求
        if (getFilteredLanguages().length <= CLUSTER_THRESHOLD) return;

        var bbox = currentViewportBbox();
        if (!bbox) {
            // 全球视图：不请求，直接用全量
            viewportRequestSeq++;
            if (clusterViewportLanguages !== languages) {
                clusterViewportLanguages = languages;
                renderMarkers();
            }
            return;
        }

        var seq = ++viewportRequestSeq;
        var url = '/Dashboard/language_map/?mode=cluster&format=json&bbox=' +
            encodeURIComponent(bbox);
        fetch(url, { headers: { 'X-Requested-With': 'XMLHttpRequest' } })
            .then(function(response) {
                return response.ok ? response.json() : null;
            })
            .then(function(data) {
                // 视图已切换或有更新的请求时丢弃本次结果，避免旧视口覆盖新视口
                if (seq !== viewportRequestSeq || currentViewMode !== 'marker') return;
                if (!data || !Array.isArray(data.points)) return;
                clusterViewportLanguages = data.points;
                renderMarkers();
            })
            .catch(function() {
                // 请求失败保留上一次成功的点集，不打断地图交互
            });
    }

    // 绑定视口事件：初始建图与 recreateMap 重建后都要调用，否则重建后视口加载失效
    function bindViewportEvents(targetMap) {
        if (!targetMap || typeof targetMap.on !== 'function') return;
        var schedule = function() {
            if (currentViewMode !== 'marker') return;
            if (viewportDebounceTimer) clearTimeout(viewportDebounceTimer);
            viewportDebounceTimer = setTimeout(requestClusterViewport, VIEWPORT_DEBOUNCE);
        };
        targetMap.on('moveend', schedule);
        targetMap.on('zoomend', schedule);
    }

    // 热力图模式：始终使用当前筛选后的数据
    function renderHeatmap() {
        clearMapLayers();

        var filtered = getFilteredLanguages();
        var heatmapData = filtered.map(function(lang) {
            return {
                lng: lang.longitude,
                lat: lang.latitude,
                weight: dangerWeights[lang.endangerment] || 0.5
            };
        });

        var seq = ++heatmapRenderSeq;

        if (!heatmapLayer) {
            map.plugin('AMap.Heatmap', function() {
                // 如果期间又切换了筛选或视图，丢弃这次异步回调
                if (seq !== heatmapRenderSeq || currentViewMode !== 'heatmap') return;

                heatmapLayer = new AMap.Heatmap(map, {
                    radius: 50,
                    opacity: [0.4, 0.9],
                    gradient: {
                        0.2: '#10b981',
                        0.4: '#f59e0b',
                        0.6: '#f97316',
                        0.8: '#ef4444',
                        1.0: '#dc2626'
                    }
                });
                heatmapLayer.setDataSet({ data: heatmapData, max: 1 });
                heatmapLayer.show();
            });
        } else {
            heatmapLayer.setDataSet({ data: heatmapData, max: 1 });
            heatmapLayer.show();
        }

        updateList();
        updateStats();
    }

    // 风险预测模式：离散风险圆点，而不是与热力图相同的平滑色块
    function buildRiskMarkers(list) {
        var result = [];

        list.forEach(function(lang) {
            var index = languageIndexOf(lang);
            var styleConfig = riskTierInfo(lang) || RISK_UNKNOWN_STYLE;
            var s = styleConfig.size;
            var marker = new AMap.Marker({
                position: new AMap.LngLat(lang.longitude, lang.latitude),
                title: lang.name,
                extData: index,
                content: '<div style="width:' + s + 'px;height:' + s + 'px;border-radius:50%;background:' +
                    styleConfig.color + ';border:2px solid #fff;box-shadow:0 1px 4px rgba(15,23,42,.35);"></div>',
                offset: new AMap.Pixel(-s / 2, -s / 2),
                zIndex: 120
            });
            marker.on('click', function() {
                showLanguageDetail(lang);
                highlightListItem(index);
            });
            result.push(marker);
        });

        return result;
    }

    // 风险聚合气泡：按簇内最高风险档着色，放大后自动还原为分色圆点
    function renderRiskClusterMarker(context) {
        var count = context.count;
        var worstRank = -1;
        var mks = context.markers || (context.cluster && context.cluster.markers) || [];
        for (var i = 0; i < mks.length; i++) {
            var idx = mks[i] && mks[i].getExtData ? mks[i].getExtData() : null;
            if (typeof idx === 'number' && languages[idx]) {
                var rank = RISK_TIER_RANK[languages[idx].riskTier];
                if (rank !== undefined && rank > worstRank) worstRank = rank;
            }
        }
        var worstTier = worstRank >= 0 ? RISK_TIERS[RISK_TIER_ORDER[worstRank]] : null;
        var color = worstTier ? worstTier.color : 'rgba(15,118,110,.94)';
        var size = count >= 1000 ? 54 : count >= 100 ? 48 : count >= 10 ? 42 : 34;
        var el = document.createElement('div');
        el.style.cssText = 'width:' + size + 'px;height:' + size + 'px;line-height:' + size + 'px;' +
            'border-radius:50%;background:' + color + ';border:3px solid #fff;' +
            'color:#fff;font-weight:700;text-align:center;font-size:' + Math.round(size * 0.34) + 'px;' +
            'box-shadow:0 3px 10px rgba(15,23,42,.28);';
        el.textContent = count;
        context.marker.setContent(el);
        if (typeof context.marker.setAnchor === 'function') {
            context.marker.setAnchor('center');
        }
    }

    function updateRiskCalibrationNote() {
        var noteEl = document.getElementById('riskCalibrationNote');
        if (!noteEl) return;
        var status = calibrationStatusText();
        noteEl.textContent = status.text;
        noteEl.classList.toggle('is-uncalibrated', !status.applied);
    }

    // 说明三档计数的作用范围：随筛选/搜索变化，且与全库总数存在“暂无预测/无坐标”的差
    function updateRiskScopeNote(tierSum) {
        var el = document.getElementById('riskScopeNote');
        if (!el) return;
        var scopeCount = getFilteredLanguages().length;
        var totalRecords = totalLanguages || languages.length;
        var noCoord = Math.max(totalRecords - languages.length, 0);
        var missing = Math.max(scopeCount - tierSum, 0);
        var text = '当前筛选/搜索范围内可上图 ' + scopeCount + ' 条，三档合计 ' + tierSum + ' 条。';
        if (missing > 0) {
            text += '其余 ' + missing + ' 条暂无风险预测，未计入三档。';
        }
        if (noCoord > 0) {
            text += '全库 ' + totalRecords + ' 条中另有 ' + noCoord + ' 条缺少坐标、未上图。';
        }
        el.textContent = text;
    }

    function updateRiskPanel(list, top) {
        var counts = { low: 0, medium: 0, high: 0 };
        list.forEach(function(lang) {
            if (counts.hasOwnProperty(lang.riskTier)) {
                counts[lang.riskTier]++;
            }
        });

        document.getElementById('riskCountLow').textContent = counts.low;
        document.getElementById('riskCountMedium').textContent = counts.medium;
        document.getElementById('riskCountHigh').textContent = counts.high;

        updateRiskScopeNote(counts.low + counts.medium + counts.high);
        updateRiskCalibrationNote();

        var listEl = document.getElementById('riskTopList');
        listEl.innerHTML = '';
        if (!top.length) {
            // 无命中/无预测时给一行空状态，避免 0/0/0 + 空列表看起来像没加载出来
            var emptyItem = document.createElement('li');
            emptyItem.className = 'risk-top-empty';
            emptyItem.textContent = '当前搜索/筛选下没有可展示的风险预测';
            listEl.appendChild(emptyItem);
            return;
        }
        top.slice(0, 7).forEach(function(lang) {
            var li = document.createElement('li');
            li.className = 'risk-top-item';
            li.innerHTML = '<span>' + escapeHtml(lang.name) + '</span>' +
                '<span class="risk-top-score">' + riskPctText(lang) + '</span>';
            li.onclick = function() {
                focusOnLanguage(lang);
            };
            listEl.appendChild(li);
        });
    }

    function renderRisk() {
        clearMapLayers();

        var filtered = getFilteredLanguages().filter(hasRiskProb);
        var top = filtered.slice().sort(function(a, b) {
            return Number(b.riskProbPct) - Number(a.riskProbPct);
        });

        // 每个语言一个按风险分色/分大小的圆点，坐标即真实经纬度
        var dots = buildRiskMarkers(filtered);
        markers = dots.slice(); // 统一交给 clearMapLayers 清理

        // 点位较多时聚合，密集区显示数量气泡而不是挤成一团
        if (filtered.length > CLUSTER_THRESHOLD) {
            addClusterLayer(dots, 55, 16, renderRiskClusterMarker);
        } else if (dots.length) {
            map.add(dots);
        }

        // 高危概率最高的语言叠加概率标签，形成“预警点”而不是一片红色热区
        top.slice(0, 10).forEach(function(lang) {
            var index = languageIndexOf(lang);
            var pctText = riskPctText(lang);
            var label = new AMap.Marker({
                position: new AMap.LngLat(lang.longitude, lang.latitude),
                title: lang.name + ' · 高危概率 ' + pctText,
                content: '<div class="risk-score-label">' + pctText + '</div>',
                offset: new AMap.Pixel(-18, -30),
                zIndex: 130
            });
            label.on('click', function() {
                showLanguageDetail(lang);
                highlightListItem(index);
            });
            markers.push(label);
            map.add(label);
        });

        updateRiskPanel(filtered, top);
        updateList();
        updateStats();
        scheduleMapResize();
    }

    function setPanelMode(mode) {
        var legend = document.getElementById('endangermentLegendCard');
        var risk = document.getElementById('riskLegendCard');
        if (mode === 'risk') {
            legend.style.display = 'none';
            risk.style.display = 'block';
        } else {
            legend.style.display = 'block';
            risk.style.display = 'none';
        }
    }

    // 根据当前视图模式刷新地图
    function renderCurrentView() {
        setPanelMode(currentViewMode);
        if (currentViewMode === 'heatmap') {
            renderHeatmap();
        } else if (currentViewMode === 'risk') {
            renderRisk();
        } else {
            renderMarkers();
        }
    }

    // 更新语言列表
    function escapeHtml(value) {
        return String(value == null ? '' : value).replace(/[&<>"']/g, function(ch) {
            return {'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[ch];
        });
    }

    function formatSpeakers(value) {
        var n = Number(value);
        return n > 0 ? '约' + n.toLocaleString() + '人' : '数据未知';
    }

    // 列表徽标：聚合态区分为“视口内 / 全部”，避免误以为地图丢点
    function updateListCountBadge(fullCount) {
        var badgeEl = document.getElementById('filteredCount');
        var clusterView = currentViewMode === 'marker' && !searchTerm && fullCount > CLUSTER_THRESHOLD;
        var viewportApplied = clusterViewportLanguages !== languages;
        badgeEl.textContent = clusterView
            ? (viewportApplied
                ? '视口 ' + getClusterLanguages().length + ' / 全部 ' + fullCount
                : '全部 ' + fullCount)
            : fullCount;
    }

    function createListItem(lang) {
        var li = document.createElement('li');
        li.className = 'lang-list-item';
        li.setAttribute('data-index', languageIndexOf(lang));
        var color = dangerColors[lang.endangerment] || '#64748b';
        var badge = lang.endangerment;
        // 风险模式下列表与地图点使用同一套三档口径，避免同一语言两处颜色不一致
        if (currentViewMode === 'risk') {
            var tierInfo = riskTierInfo(lang);
            color = tierInfo ? tierInfo.color : '#64748b';
            badge = tierInfo
                ? tierInfo.label + (hasRiskProb(lang) ? ' ' + riskPctText(lang) : '')
                : '暂无预测';
        }
        li.innerHTML = '<div class="lang-dot" style="background:' + color + ';"></div>' +
            '<div class="lang-info"><div class="lang-name">' + escapeHtml(lang.name) + '</div><div class="lang-meta">' + escapeHtml(lang.region) + ' · ' + escapeHtml(formatSpeakers(lang.speakers)) + '</div></div>' +
            '<span class="lang-badge" style="background:' + color + ';">' + escapeHtml(badge) + '</span>';
        li.onclick = function() {
            focusOnLanguage(lang);
        };
        return li;
    }

    // 追加下一页列表项，替代一次性重建 3394 条 DOM
    function appendListPage() {
        if (listRenderOffset >= listRenderItems.length) return;
        var listEl = document.getElementById('langList');
        var moreItem = listEl.querySelector('.lang-list-more');
        if (moreItem) listEl.removeChild(moreItem);

        var end = Math.min(listRenderOffset + LIST_PAGE_SIZE, listRenderItems.length);
        var fragment = document.createDocumentFragment();
        for (var i = listRenderOffset; i < end; i++) {
            fragment.appendChild(createListItem(listRenderItems[i]));
        }
        listEl.appendChild(fragment);
        listRenderOffset = end;

        if (listRenderOffset < listRenderItems.length) {
            var more = document.createElement('li');
            more.className = 'lang-list-more';
            more.textContent = '加载更多（剩余 ' + (listRenderItems.length - listRenderOffset) + ' 条）';
            more.onclick = appendListPage;
            listEl.appendChild(more);
        }
    }

    // 保证某个语言在列表里已渲染（点击地图点/详情跳转时可能需要翻页）
    function ensureListItemRendered(lang) {
        var pos = listRenderItems.indexOf(lang);
        if (pos === -1) return;
        while (listRenderOffset <= pos && listRenderOffset < listRenderItems.length) {
            appendListPage();
        }
    }

    function updateList() {
        var listEl = document.getElementById('langList');
        listEl.innerHTML = '';

        var filteredLangs = getFilteredLanguages();
        listRenderItems = filteredLangs;
        listRenderOffset = 0;
        updateListCountBadge(filteredLangs.length);

        if (filteredLangs.length === 0) {
            listEl.innerHTML = '<li class="empty-state"><div class="empty-icon"><i class="bi bi-search"></i></div>未找到匹配的语言</li>';
            return;
        }

        appendListPage();
    }

    // 聚焦语言
    function focusOnLanguage(lang) {
        map.setCenter([lang.longitude, lang.latitude]);
        map.setZoom(6);
        showLanguageDetail(lang);

        // 该项可能尚未渲染（列表分页），先补齐
        ensureListItemRendered(lang);

        // 高亮列表项
        document.querySelectorAll('.lang-list-item').forEach(function(item) {
            item.classList.remove('active');
        });
        var listItems = document.querySelectorAll('.lang-list-item');
        listItems.forEach(function(item) {
            if (languages[item.getAttribute('data-index')] === lang) {
                item.classList.add('active');
                item.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
            }
        });
    }

    // 高亮列表项
    function highlightListItem(index) {
        ensureListItemRendered(languages[index]);
        document.querySelectorAll('.lang-list-item').forEach(function(item) {
            item.classList.remove('active');
        });
        document.querySelectorAll('.lang-list-item[data-index="' + index + '"]').forEach(function(item) {
            item.classList.add('active');
            item.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
        });
    }

    // 显示语言详情
    function showLanguageDetail(lang) {
        var panel = document.getElementById('langDetailPanel');
        document.getElementById('detailName').textContent = lang.name;
        var badgeEl = document.getElementById('detailBadge');
        var tierInfo = currentViewMode === 'risk' ? riskTierInfo(lang) : null;
        if (currentViewMode === 'risk') {
            // 风险模式下徽标与列表/地图点同用三档口径；濒危等级降为辅助信息
            badgeEl.textContent = tierInfo
                ? tierInfo.label + (hasRiskProb(lang) ? ' ' + riskPctText(lang) : '')
                : '暂无预测';
            badgeEl.style.backgroundColor = tierInfo ? tierInfo.color : '#64748b';
        } else {
            badgeEl.textContent = lang.endangerment;
            badgeEl.style.backgroundColor = dangerColors[lang.endangerment] || '#64748b';
        }
        document.getElementById('detailSpeakers').textContent = formatSpeakers(lang.speakers);
        document.getElementById('detailRegion').textContent = lang.region;
        document.getElementById('detailFamily').textContent = lang.family;
        document.getElementById('detailCoords').textContent = lang.latitude.toFixed(4) + ', ' + lang.longitude.toFixed(4);
        var riskText = buildRiskDetailText(lang);
        if (currentViewMode === 'risk') {
            riskText += '（濒危等级：' + lang.endangerment + '）';
        }
        document.getElementById('detailRisk').textContent = riskText;
        panel.classList.add('show');
    }

    window.closeDetail = function() {
        document.getElementById('langDetailPanel').classList.remove('show');
    };

    // 更新统计
    function updateStats() {
        document.getElementById('totalCount').textContent = languages.length;

        var totalSpeakers = languages.reduce(function(sum, lang) {
            var num = parseInt(String(lang.speakers || '').replace(/[^0-9]/g, '')) || 0;
            return sum + num;
        }, 0);

        var countByLevel = {
            'all': languages.length,
            '不安全': 0,
            '危险': 0,
            '濒危': 0,
            '垂危': 0,
            '灭绝': 0,
            '复苏': 0,
            '安全': 0,
            '未分类': 0
        };

        languages.forEach(function(lang) {
            if (countByLevel.hasOwnProperty(lang.endangerment)) {
                countByLevel[lang.endangerment]++;
            }
        });

        document.getElementById('totalSpeakers').textContent = totalSpeakers.toLocaleString();
        document.getElementById('countAll').textContent = countByLevel.all;
        document.getElementById('countUnsafe').textContent = countByLevel['不安全'];
        document.getElementById('countDanger').textContent = countByLevel['危险'];
        document.getElementById('countEndangered').textContent = countByLevel['濒危'];
        document.getElementById('countSerious').textContent = countByLevel['垂危'];
        document.getElementById('countExtinct').textContent = countByLevel['灭绝'];
        document.getElementById('countAwakening').textContent = countByLevel['复苏'];
        document.getElementById('countSafe').textContent = countByLevel['安全'];
        document.getElementById('countUnknown').textContent = countByLevel['未分类'];
    }

    // 切换视图模式
    function switchView(mode, btn) {
        currentViewMode = mode;

        document.querySelectorAll('.toolbar-btn').forEach(function(item) {
            item.classList.remove('active');
        });

        var target = btn || (window.event && window.event.target);
        if (target) {
            target.classList.add('active');
        }

        // 模式切换前显式清空所有图层（聚合/热力/风险圆点），
        // 避免异步插件回调或上一种模式残留图层与新图层叠加
        if (viewportDebounceTimer) clearTimeout(viewportDebounceTimer);
        viewportRequestSeq++;
        clusterViewportLanguages = languages;
        clearMapLayers();

        // 切模式只换图层，保留用户当前的 center/zoom
        renderCurrentView();
        scheduleMapResize();
    }
    window.switchView = switchView;

    // 搜索功能：保持当前视图模式，并做轻量防抖
    var searchRenderTimer = null;
    var previousSearchTerm = '';
    document.getElementById('searchInput').addEventListener('input', function(e) {
        var nextTerm = e.target.value;
        var cleared = !!previousSearchTerm && !nextTerm;
        previousSearchTerm = nextTerm;
        searchTerm = nextTerm;
        if (searchRenderTimer) {
            clearTimeout(searchRenderTimer);
        }
        searchRenderTimer = setTimeout(function() {
            if (cleared) {
                // 搜索期间视口点集不更新，清空后先回退全量，再按当前视口重新取数
                viewportRequestSeq++;
                clusterViewportLanguages = languages;
            }
            renderCurrentView();
            if (cleared && currentViewMode === 'marker') {
                requestClusterViewport();
            }
        }, 180);
    });

    document.getElementById('searchInput').addEventListener('keypress', function(e) {
        if (e.key === 'Enter') {
            // 空输入直接返回，避免 includes('') 恒真跳到第一条
            if (!searchTerm.trim()) return;
            // 与列表保持一致：在当前筛选 + 搜索的结果里取第一条
            var matches = getFilteredLanguages();
            if (matches.length) {
                focusOnLanguage(matches[0]);
            }
        }
    });

    // 筛选功能
    document.querySelectorAll('.filter-chip').forEach(function(chip) {
        chip.addEventListener('click', function() {
            document.querySelectorAll('.filter-chip').forEach(function(c) { c.classList.remove('active'); });
            chip.classList.add('active');
            currentFilter = chip.getAttribute('data-filter');
            renderCurrentView();
        });
    });

    // 初始化：默认标记点模式
    renderCurrentView();
    updateStats();
    scheduleMapResize();
    setTimeout(resizeMap, 300);

})();
