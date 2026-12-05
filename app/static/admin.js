// 管理后台的一点点 JS。htmx 2.x 默认**不 swap 4xx 响应**，
// 那样「坏 spec 被拒」的报错在界面上根本不会显示——校验信息必须给人看见。
// 所以让 4xx 也参与 swap（仍然记为 error，控制台能看到）。
'use strict';
if (window.htmx) {
  htmx.config.responseHandling = [
    { code: '204', swap: false },
    { code: '[23]..', swap: true },
    { code: '4..', swap: true, error: true },
    { code: '5..', swap: false, error: true },
  ];
}
