import { createApp } from 'vue';
import { createPinia } from 'pinia';
import ElementPlus from 'element-plus';
import zhCn from 'element-plus/es/locale/lang/zh-cn';
import { router } from './router';
import OperationsLayout from './layouts/OperationsLayout.vue';
import '../shared/styles/base.css';

createApp(OperationsLayout).use(createPinia()).use(router).use(ElementPlus, { locale: zhCn }).mount('#app');
