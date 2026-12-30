import pyecharts.options as opts
from pyecharts.charts import Line
import pandas as pd
from pyecharts.globals import ThemeType
data = pd.read_excel('../../data/trade_result/raw_oil/版本2/数据检查/原油最小涨幅阈值_0.023/20240110_ta.xlsx')

# data = data.loc[:10]
min_1 = data['最低价'].min() -1000
max_1 = data['累计最高价'].max() + 5000
min_2 = data['原油最新价'].min() -1000
max_2 = data['原油最新价'].max() + 5000
code = data['品种'].values[0]
c = (
    Line(init_opts=opts.InitOpts(page_title=f"{code}_{data['日期'].values[0]}",width='1500px',height='900px',theme=ThemeType.LIGHT))
    .add_xaxis(data['时间'].tolist())
    .add_yaxis(
        f"{code}最新价",
        data['收盘价'].tolist(),
        markpoint_opts=opts.MarkPointOpts(
        data=[opts.MarkPointItem(name="自定义标记点", coord=[data.loc[3,'时间'], data.loc[3,'收盘价']], value=0,symbol_size=10)],
            symbol='circle'
        ),
        label_opts=opts.LabelOpts(is_show=False)
    )
    # .extend_axis(yaxis=opts.AxisOpts(min_=min_2,max_=max_2,type_='value',name='原油价格',position='right',splitline_opts= opts.SplitLineOpts(is_show=False)))
    # .add_yaxis(
    #     f"{code}成交均价",
    #     data['成交均价'].tolist(),
    #     yaxis_index=0,
    #     label_opts=opts.LabelOpts(is_show=False)
    # )
    # .add_yaxis(
    #     f"{code}最高价",
    #     data['累计最高价'].tolist(),
    #     yaxis_index=0,
    #     label_opts=opts.LabelOpts(is_show=False)
    # )
    # .add_yaxis(
    #     f"{code}前一天最高价",
    #     data['前1日最高价'].tolist(),
    #     yaxis_index=0,
    #     label_opts=opts.LabelOpts(is_show=False)
    # )
    # .add_yaxis(
    #         "原油最新价",
    #         data['原油最新价'].tolist(),
    #         yaxis_index=1,
    #         label_opts=opts.LabelOpts(is_show=False)
    #     )
    # .add_yaxis(
    #         "原油成交均价",
    #         data['原油成交均价'].tolist(),
    #         yaxis_index=1,
    #         label_opts=opts.LabelOpts(is_show=False)
    #     )
    # .add_yaxis(
    #     "原油前一天最高价",
    #     data['原油前1日最高价'].tolist(),
    #     yaxis_index=1,
    #     label_opts=opts.LabelOpts(is_show=False)
    # )
    .set_global_opts(title_opts=opts.TitleOpts(title=f"{code}_{data['日期'].values[0]}",pos_top='bottom',pos_left='center'),
                     toolbox_opts=opts.ToolboxOpts(is_show=True,
                    feature = opts.ToolBoxFeatureOpts(save_as_image=opts.ToolBoxFeatureSaveAsImageOpts(type_='jpeg',name=f"{code}_{data['日期'].values[0]}",background_color='white'))),
                     yaxis_opts=opts.AxisOpts(min_=min_1,max_=max_1,name='品种价格',splitline_opts= opts.SplitLineOpts(is_show=False)),
                     datazoom_opts=opts.DataZoomOpts(is_show=True,type_='inside'),
                     xaxis_opts=opts.AxisOpts(splitline_opts= opts.SplitLineOpts(is_show=False))
                     )
    .render("pf.html")
)