Pod::Spec.new do |s|
  s.name           = 'AanyaIntake'
  s.version        = '1.0.0'
  s.summary        = 'Paste and drop any file into aanya'
  s.license        = 'UNLICENSED'
  s.author         = 'aanya'
  s.homepage       = 'https://doitaanya.com'
  s.platforms      = { :ios => '16.4' }
  s.swift_version  = '5.9'
  s.source         = { git: '' }
  s.static_framework = true
  s.dependency 'ExpoModulesCore'
  s.source_files = '**/*.{h,m,swift}'
end
