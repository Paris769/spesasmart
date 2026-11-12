// Il font remoto non serve per verificare la compilazione dello scanner.
module.exports = new Proxy({}, {
  get: () => "@font-face { font-family: 'Inter'; src: local('Arial'); font-style: normal; font-weight: 100 900; }",
});
