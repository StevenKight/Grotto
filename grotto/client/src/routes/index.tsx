// src/routes/index.tsx
import { createBrowserRouter } from 'react-router'
import AppLayout from '@/routes/layouts/AppLayout'
import AuthLayout from '@/routes/layouts/AuthLayout'
import Login from '@/routes/auth/Login'
import Register from '@/routes/auth/Register'
import Home from '@/routes/pages/Home'
import Movies from '@/routes/pages/Movies'
import Shows from '@/routes/pages/Shows'
import Anime from '@/routes/pages/Anime'
import MyList from '@/routes/pages/MyList'
import Search from '@/routes/pages/Search'
import TitleDetail from '@/routes/pages/TitleDetail'
import Dev from '@/routes/pages/Dev'

export const router = createBrowserRouter([
  {
    element: <AuthLayout />,
    children: [
      { path: '/login', element: <Login /> },
      { path: '/register', element: <Register /> },
    ],
  },
  {
    element: <AppLayout />, // protected routes go here
    children: [
      { path: '/', element: <Home /> },
      { path: '/movies', element: <Movies /> },
      { path: '/shows', element: <Shows /> },
      { path: '/anime', element: <Anime /> },
      { path: '/my-list', element: <MyList /> },
      { path: '/search', element: <Search /> },
      // The detail page is a modal with its own URL, so Back closes it and
      // a title can be linked to. `kind` rides along as a query parameter.
      { path: '/title/:tmdbId', element: <TitleDetail /> },
      // Temporary way into the detail page until the browse slice lands.
      { path: '/dev', element: <Dev /> },
    ],
  },
])
