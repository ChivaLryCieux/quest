import { useEffect, useMemo, useRef, useState } from 'react';
import { createChart, CandlestickSeries, HistogramSeries } from 'lightweight-charts';
import type { IChartApi, ISeriesApi, CandlestickData, HistogramData, Time } from 'lightweight-charts';
import { useMarketStore } from '../../stores/marketStore';

export function KLineChart() {
  const chartContainerRef = useRef<HTMLDivElement>(null);
  const chartRef = useRef<IChartApi | null>(null);
  const candleSeriesRef = useRef<ISeriesApi<'Candlestick'> | null>(null);
  const volumeSeriesRef = useRef<ISeriesApi<'Histogram'> | null>(null);
  const [timeframe, setTimeframe] = useState<'5m' | '15m' | '1h' | '1d'>('5m');
  const [switchingSymbol, setSwitchingSymbol] = useState<string | null>(null);

  const klineData = useMarketStore((s) => {
    switch (timeframe) {
      case '5m': return s.market.kline_5m;
      case '15m': return s.market.kline_15m;
      case '1h': return s.market.kline_1h;
      case '1d': return s.market.kline_1d;
      default: return s.market.kline_5m;
    }
  });
  const price = useMarketStore((s) => s.market.price);
  const symbol = useMarketStore((s) => s.account.symbol);
  const lastUpdate = useMarketStore((s) => s.lastUpdate);
  const hasPosition = useMarketStore((s) => Math.abs(s.position.size) > 1e-12);

  const currentBaseSymbol = symbol.split('/')[0].split('-')[0].toUpperCase();

  type ChartCandle = CandlestickData & { volume?: number };

  const lastHistoricalCandle = useMemo<ChartCandle | null>(() => {
    if (!klineData || klineData.length === 0) return null;
    const item = [...klineData].sort((a, b) => a[0] - b[0]).at(-1);
    if (!item) return null;
    return {
      time: Math.floor(item[0] / 1000) as Time,
      open: item[1],
      high: item[2],
      low: item[3],
      close: item[4],
      volume: item[5],
    };
  }, [klineData]);

  const overlayCandle = useMemo<ChartCandle | null>(() => {
    if (!lastHistoricalCandle) return null;
    if (!price) return lastHistoricalCandle;

    const tfSec = timeframe === '15m' ? 900 : timeframe === '1h' ? 3600 : timeframe === '1d' ? 86400 : 300;
    const nowSec = Math.floor((lastUpdate || Number(lastHistoricalCandle.time) * 1000) / 1000);
    const currentCandleTime = Math.floor(nowSec / tfSec) * tfSec;
    const lastTime = Number(lastHistoricalCandle.time);

    if (currentCandleTime > lastTime) {
      return {
        time: currentCandleTime as Time,
        open: price,
        high: price,
        low: price,
        close: price,
        volume: 0.1,
      };
    }

    return {
      ...lastHistoricalCandle,
      high: Math.max(lastHistoricalCandle.high, price),
      low: Math.min(lastHistoricalCandle.low, price),
      close: price,
    };
  }, [lastHistoricalCandle, price, timeframe, lastUpdate]);

  const handleSymbolSwitch = async (sym: string) => {
    setSwitchingSymbol(sym);
    try {
      const resp = await fetch('/api/control', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ action: 'switch_symbol', symbol: sym }),
      });
      const result = await resp.json();
      if (!resp.ok || !result.success) {
        console.error('Symbol switch rejected:', result.message || resp.statusText);
      }
    } catch (e) {
      console.error('Failed to switch symbol:', e);
    } finally {
      setSwitchingSymbol(null);
    }
  };

  // 1. 初始化图表
  useEffect(() => {
    if (!chartContainerRef.current) return;

    // 创建图表实例
    const chart = createChart(chartContainerRef.current, {
      width: chartContainerRef.current.clientWidth,
      height: chartContainerRef.current.clientHeight || 420,
      layout: {
        background: { color: '#ffffff' },
        textColor: '#9aa3b2',
        fontFamily: 'Inter, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif',
      },
      grid: {
        vertLines: { color: 'rgba(17,24,39,0.04)' },
        horzLines: { color: 'rgba(17,24,39,0.04)' },
      },
      crosshair: {
        mode: 1, // Normal
        vertLine: {
          color: '#cbd2dc',
          width: 1,
          style: 3, // Dotted
          labelBackgroundColor: '#111827',
        },
        horzLine: {
          color: '#cbd2dc',
          width: 1,
          style: 3,
          labelBackgroundColor: '#111827',
        },
      },
      timeScale: {
        borderColor: 'rgba(17,24,39,0.08)',
        timeVisible: true,
        secondsVisible: false,
      },
      rightPriceScale: {
        borderColor: 'rgba(17,24,39,0.08)',
        autoScale: true,
      },
    });

    // 创建蜡烛图系列
    const candlestickSeries = chart.addSeries(CandlestickSeries, {
      upColor: '#10b981',
      downColor: '#f43f5e',
      borderVisible: false,
      wickUpColor: '#10b981',
      wickDownColor: '#f43f5e',
    });

    // 创建成交量图系列
    const volumeSeries = chart.addSeries(HistogramSeries, {
      priceFormat: {
        type: 'volume',
      },
      priceScaleId: '', // 叠放在底部作为副图
    });

    volumeSeries.priceScale().applyOptions({
      scaleMargins: {
        top: 0.8, // 占图表底部 20% 高度
        bottom: 0,
      },
    });

    chartRef.current = chart;
    candleSeriesRef.current = candlestickSeries;
    volumeSeriesRef.current = volumeSeries;

    // 监听容器大小自适应
    const handleResize = () => {
      if (chartContainerRef.current && chartRef.current) {
        chartRef.current.resize(
          chartContainerRef.current.clientWidth,
          chartContainerRef.current.clientHeight || 420
        );
      }
    };
    const resizeObserver = new ResizeObserver(handleResize);
    resizeObserver.observe(chartContainerRef.current);

    return () => {
      resizeObserver.disconnect();
      chart.remove();
    };
  }, []);

  // 2. 载入历史 K 线数据
  useEffect(() => {
    if (!candleSeriesRef.current || !volumeSeriesRef.current || !klineData || klineData.length === 0) return;

    try {
      // 解析格式：[timestamp, open, high, low, close, volume]
      const formattedCandles: CandlestickData[] = [];
      const formattedVolume: HistogramData[] = [];

      // 过滤并排序，轻量图表要求时间递增且不重复
      const uniqueCandles = Array.from(
        new Map(klineData.map((item) => [Math.floor(item[0] / 1000), item])).values()
      ).sort((a, b) => a[0] - b[0]);

      uniqueCandles.forEach((item) => {
        const timeSec = Math.floor(item[0] / 1000);
        const openPrice = item[1];
        const highPrice = item[2];
        const lowPrice = item[3];
        const closePrice = item[4];
        const vol = item[5];

        formattedCandles.push({
          time: timeSec as Time,
          open: openPrice,
          high: highPrice,
          low: lowPrice,
          close: closePrice,
        });

        formattedVolume.push({
          time: timeSec as Time,
          value: vol,
          color: closePrice >= openPrice ? 'rgba(16, 185, 129, 0.12)' : 'rgba(244, 63, 94, 0.12)',
        });
      });

      candleSeriesRef.current.setData(formattedCandles);
      volumeSeriesRef.current.setData(formattedVolume);

      // 自适应缩放所有K线到可见区域
      if (chartRef.current) {
        chartRef.current.timeScale().fitContent();
      }
    } catch (e) {
      console.error('Failed to parse kline history:', e);
    }
  }, [klineData]);

  // 3. 实时价格 Tick 更新最后一根 K 线（蜡烛状态由 useMemo 派生，effect 只同步图表外部系统）
  useEffect(() => {
    if (!candleSeriesRef.current || !volumeSeriesRef.current || !overlayCandle) return;

    candleSeriesRef.current.update({
      time: overlayCandle.time,
      open: overlayCandle.open,
      high: overlayCandle.high,
      low: overlayCandle.low,
      close: overlayCandle.close,
    });
    volumeSeriesRef.current.update({
      time: overlayCandle.time,
      value: overlayCandle.volume || 0.1,
      color: overlayCandle.close >= overlayCandle.open ? 'rgba(16, 185, 129, 0.12)' : 'rgba(244, 63, 94, 0.12)',
    });
  }, [overlayCandle]);

  return (
    <div className="island flex h-full w-full flex-col overflow-hidden p-4">
      {/* Top island toolbar */}
      <div className="mb-3 flex flex-wrap items-center justify-between gap-3 select-none">
        <div className="flex items-center gap-3 rounded-full bg-[var(--bg-subtle)] px-3 py-1.5">
          <span className="text-[13px] font-semibold text-[var(--text-primary)]">{symbol}</span>
          <span className="font-mono text-[10px] text-[var(--text-muted)]">{timeframe}</span>
          <div className="h-3 w-px bg-[var(--border-strong)]" />
          <span className="font-mono text-[11px] text-[var(--text-secondary)]">
            O {overlayCandle?.open?.toFixed(1) || '—'}
          </span>
          <span className="font-mono text-[11px] text-[var(--green)]">
            H {overlayCandle?.high?.toFixed(1) || '—'}
          </span>
          <span className="font-mono text-[11px] text-[var(--red)]">
            L {overlayCandle?.low?.toFixed(1) || '—'}
          </span>
          <span className="font-mono text-[11px] text-[var(--text-secondary)]">
            C {overlayCandle?.close?.toFixed(1) || '—'}
          </span>
        </div>

        <div className="flex items-center gap-2">
          <div className="flex rounded-full bg-[var(--bg-subtle)] p-1">
            {['BTC', 'ETH', 'SOL'].map((sym) => {
              const isActive = currentBaseSymbol === sym;
              const isPending = switchingSymbol === sym;
              return (
                <button
                  key={sym}
                  onClick={() => !isActive && !switchingSymbol && handleSymbolSwitch(sym)}
                  disabled={!!switchingSymbol || hasPosition}
                  title={hasPosition ? '持仓中禁止切换标的' : undefined}
                  className={`rounded-full px-3 py-1 text-xs font-medium transition-all cursor-pointer ${
                    isActive
                      ? 'bg-white text-[var(--text-primary)] shadow-sm'
                      : 'text-[var(--text-muted)] hover:text-[var(--text-secondary)]'
                  } ${isPending ? 'animate-pulse' : ''}`}
                >
                  {sym}
                </button>
              );
            })}
          </div>

          <div className="flex rounded-full bg-[var(--bg-subtle)] p-1">
            {[
              { label: '5m', value: '5m' },
              { label: '15m', value: '15m' },
              { label: '1h', value: '1h' },
              { label: '1d', value: '1d' }
            ].map((tf) => {
              const isActive = timeframe === tf.value;
              return (
                <button
                  key={tf.value}
                  onClick={() => setTimeframe(tf.value as '5m' | '15m' | '1h' | '1d')}
                  className={`rounded-full px-3 py-1 font-mono text-xs transition-all cursor-pointer ${
                    isActive
                      ? 'bg-white text-[var(--text-primary)] shadow-sm'
                      : 'text-[var(--text-muted)] hover:text-[var(--text-secondary)]'
                  }`}
                >
                  {tf.label}
                </button>
              );
            })}
          </div>
        </div>
      </div>

      <div ref={chartContainerRef} className="min-h-0 w-full flex-1" />
    </div>
  );
}
