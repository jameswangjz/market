import lockup from './assets/brands/ccteg/logo-lockup.png'
import mark from './assets/brands/ccteg/logo-mark.png'
import knockout from './assets/brands/ccteg/logo-knockout.png'

const brands = {
  default: { id: 'default', name: 'market', logo: null },
  ccteg: {
    id: 'ccteg',
    name: '天地奔牛',
    title: '天地奔牛数据集运营服务管理平台',
    themeColor: '#00447d',
    logo: { lockup, mark, knockout },
  },
}

const selected = (import.meta.env.VITE_BRAND || 'default').trim().toLowerCase()
export const brand = Object.hasOwn(brands, selected) ? brands[selected] : brands.default

export function applyBrand(document) {
  document.documentElement.dataset.brand = brand.id
  if (!brand.logo) return

  document.title = brand.title
  document.querySelector('meta[name="theme-color"]')?.setAttribute('content', brand.themeColor)
  const icon = document.createElement('link')
  icon.rel = 'icon'
  icon.type = 'image/png'
  icon.href = brand.logo.mark
  document.head.append(icon)
}
