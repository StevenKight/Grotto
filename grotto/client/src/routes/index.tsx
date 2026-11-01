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
      // There is no route for a title: the detail modal covers whichever of
      // these is underneath rather than replacing it. See TitleModalContext.
    ],
  },
])
