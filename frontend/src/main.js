import { createApp } from 'vue'
import App from './App.vue'
import { applyBrand } from './brand.js'
import './style.css'
import './brand.css'

applyBrand(document)
createApp(App).mount('#app')
