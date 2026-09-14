import React from 'react'
import ReactDOM from 'react-dom/client'
import App from './App'
import './styles.css'
import './styles-f1.css'
import './styles-f2.css'
import './styles-f3.css'
import './styles-f4.css'
import './styles-f5.css'
import './styles-f6.css'
import './styles-daily.css'
import './styles-operator.css'

const el = document.getElementById('root')
if (el) {
  ReactDOM.createRoot(el).render(
    <React.StrictMode>
      <App />
    </React.StrictMode>,
  )
}
